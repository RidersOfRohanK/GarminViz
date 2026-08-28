# validate.py
#
# Spec §8: Validation layer.
#
# All checks flag — they do not drop rows.
# Returns a ValidationReport that the pipeline logs to the run manifest.

from __future__ import annotations

from dataclasses import dataclass, field

from decode import DecodedFit


@dataclass
class ValidationIssue:
    activity_id: str
    check: str
    detail: str
    severity: str = "warning"  # 'warning' | 'error'


@dataclass
class ValidationReport:
    issues: list[ValidationIssue] = field(default_factory=list)

    def warn(self, aid: str, check: str, detail: str) -> None:
        self.issues.append(ValidationIssue(aid, check, detail, "warning"))

    def error(self, aid: str, check: str, detail: str) -> None:
        self.issues.append(ValidationIssue(aid, check, detail, "error"))

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)

    def summary(self) -> dict:
        return {
            "total_issues": len(self.issues),
            "errors": sum(1 for i in self.issues if i.severity == "error"),
            "warnings": sum(1 for i in self.issues if i.severity == "warning"),
        }

    def print(self) -> None:
        if not self.issues:
            print("  Validation: ✓ no issues found")
            return
        for issue in self.issues:
            icon = "✗" if issue.severity == "error" else "⚠"
            print(f"  {icon} [{issue.activity_id}] {issue.check}: {issue.detail}")


# ── Check functions ────────────────────────────────────────────────────────────

_MAX_SUSTAINED_SPEED_MS = 10.0  # ~36 km/h walking threshold for flagging
_LAT_BOUNDS = (-90.0, 90.0)
_LON_BOUNDS = (-180.0, 180.0)
_DURATION_TOLERANCE_SEC = 5


def _check_structural(fit: DecodedFit, report: ValidationReport) -> None:
    """§8.1 Structural checks."""
    aid = fit.garmin_activity_id

    # Every decoded activity must have a garmin_activity_id
    if not aid:
        report.error(
            fit.source_file_id, "missing_activity_id", "garmin_activity_id is empty"
        )

    # Activity must have ≥ 1 record
    if not fit.records:
        report.warn(aid, "no_records", "zero record messages decoded")

    # Timestamps must be non-decreasing within each activity
    timestamps = [r["timestamp"] for r in fit.records if r.get("timestamp") is not None]
    for i in range(1, len(timestamps)):
        if timestamps[i] < timestamps[i - 1]:
            report.warn(
                aid,
                "non_monotonic_timestamps",
                f"timestamp regression at record index {i}: "
                f"{timestamps[i - 1]} → {timestamps[i]}",
            )
            break  # report once per activity


def _check_gps(fit: DecodedFit, report: ValidationReport) -> None:
    """§8.2 GPS validation — flag, do not drop."""
    aid = fit.garmin_activity_id

    for i, rec in enumerate(fit.records):
        lat = rec.get("lat")
        lon = rec.get("lon")

        if lat is not None and not (_LAT_BOUNDS[0] <= lat <= _LAT_BOUNDS[1]):
            report.warn(aid, "invalid_lat", f"record {i}: lat={lat:.6f} out of bounds")

        if lon is not None and not (_LON_BOUNDS[0] <= lon <= _LON_BOUNDS[1]):
            report.warn(aid, "invalid_lon", f"record {i}: lon={lon:.6f} out of bounds")

    # Flag sustained speed > threshold
    speeds = [r["speed"] for r in fit.records if r.get("speed") is not None]
    sustained_count = sum(1 for s in speeds if s > _MAX_SUSTAINED_SPEED_MS)
    if sustained_count > 3:
        report.warn(
            aid,
            "high_speed",
            f"{sustained_count} record(s) with speed > {_MAX_SUSTAINED_SPEED_MS} m/s",
        )

    # Flag distance regressions
    distances = [r["distance"] for r in fit.records if r.get("distance") is not None]
    for i in range(1, len(distances)):
        if distances[i] < distances[i - 1] - 0.1:  # 10 cm tolerance
            report.warn(
                aid,
                "distance_regression",
                f"cumulative distance decreased at record {i}: "
                f"{distances[i - 1]:.1f} → {distances[i]:.1f} m",
            )
            break


def _check_time_consistency(fit: DecodedFit, report: ValidationReport) -> None:
    """§8.3 Time consistency — duration = end - start ± 5 s."""
    aid = fit.garmin_activity_id

    for i, sess in enumerate(fit.sessions):
        start = sess.get("start_time")
        end = sess.get("end_time")
        elapsed = sess.get("total_elapsed_time")

        if start and end and elapsed:
            actual_dur = end - start
            if abs(actual_dur - elapsed) > _DURATION_TOLERANCE_SEC:
                report.warn(
                    aid,
                    "duration_mismatch",
                    f"session {i}: end-start={actual_dur}s vs "
                    f"total_elapsed_time={elapsed}s "
                    f"(diff={abs(actual_dur - elapsed)}s)",
                )

    # Check overall activity time span against record span
    rec_ts = [r["timestamp"] for r in fit.records if r.get("timestamp") is not None]
    if rec_ts and fit.sessions:
        sess_start = min(s["start_time"] for s in fit.sessions if s.get("start_time"))
        rec_start = min(rec_ts)
        if abs(rec_start - sess_start) > 60:
            report.warn(
                aid,
                "session_record_start_gap",
                f"session start={sess_start} vs first record={rec_start} "
                f"(gap={abs(rec_start - sess_start)}s)",
            )


# ── Public entry point ─────────────────────────────────────────────────────────


def validate(fits: list[DecodedFit]) -> ValidationReport:
    """
    Run all validation checks across a list of DecodedFit objects.
    Returns a ValidationReport with any flagged issues.
    """
    report = ValidationReport()
    for fit in fits:
        _check_structural(fit, report)
        _check_gps(fit, report)
        _check_time_consistency(fit, report)
    return report
