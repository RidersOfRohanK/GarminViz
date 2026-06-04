# strava_client.py

import requests
from auth import get_access_token

BASE_URL = "https://www.strava.com/api/v3"


class StravaClient:
    """Authenticated client for the Strava API v3."""

    # ── Core ──────────────────────────────────────────────────

    def _request(self, method: str, path: str, **kwargs) -> dict | list:
        """Make an authenticated request and return parsed JSON."""
        resp = requests.request(
            method,
            f"{BASE_URL}{path}",
            headers={"Authorization": f"Bearer {get_access_token()}"},
            **kwargs,
        )
        if resp.status_code == 429:
            raise RuntimeError("Rate limit hit — slow down and retry later")
        resp.raise_for_status()
        return resp.json()

    # ── Athlete ───────────────────────────────────────────────

    def get_athlete(self) -> dict:
        """Get the authenticated athlete's profile."""
        return self._request("GET", "/athlete")

    def get_athlete_stats(self, athlete_id: int) -> dict:
        """Get YTD and all-time stats for an athlete."""
        return self._request("GET", f"/athletes/{athlete_id}/stats")

    def get_athlete_zones(self) -> dict:
        """Get heart rate and power zones for the authenticated athlete."""
        return self._request("GET", "/athlete/zones")

    def update_athlete(self, **fields) -> dict:
        """Update mutable fields on the authenticated athlete profile."""
        return self._request("PUT", "/athlete", params=fields)

    # ── Activities ────────────────────────────────────────────

    def get_activity(self, activity_id: int, include_all_efforts: bool = False) -> dict:
        """Get a single activity by ID (detailed representation)."""
        return self._request(
            "GET",
            f"/activities/{activity_id}",
            params={"include_all_efforts": include_all_efforts},
        )

    def get_activities(
        self,
        page: int = 1,
        per_page: int = 30,
        before: int | None = None,
        after: int | None = None,
    ) -> list[dict]:
        """List the athlete's activities (one page). per_page max is 200."""
        params: dict = {"page": page, "per_page": per_page}
        if before is not None:
            params["before"] = before
        if after is not None:
            params["after"] = after
        return self._request("GET", "/athlete/activities", params=params)

    def get_all_activities(
        self,
        before: int | None = None,
        after: int | None = None,
    ) -> list[dict]:
        """Fetch every activity by iterating pages until Strava returns empty."""
        all_activities, page = [], 1
        while True:
            batch = self.get_activities(
                page=page, per_page=200, before=before, after=after
            )
            if not batch:
                break
            all_activities.extend(batch)
            page += 1
        return all_activities

    def create_activity(
        self,
        name: str,
        sport_type: str,
        start_date_local: str,
        elapsed_time: int,
        description: str = "",
        distance: float = 0.0,
        trainer: bool = False,
        commute: bool = False,
    ) -> dict:
        """Create a manual activity. Requires activity:write scope."""
        return self._request(
            "POST",
            "/activities",
            data={
                "name": name,
                "sport_type": sport_type,
                "start_date_local": start_date_local,
                "elapsed_time": elapsed_time,
                "description": description,
                "distance": distance,
                "trainer": int(trainer),
                "commute": int(commute),
            },
        )

    def update_activity(self, activity_id: int, **fields) -> dict:
        """Update mutable fields on an activity. Requires activity:write scope."""
        return self._request("PUT", f"/activities/{activity_id}", json=fields)

    def get_activity_laps(self, activity_id: int) -> list[dict]:
        """List laps for an activity."""
        return self._request("GET", f"/activities/{activity_id}/laps")

    def get_activity_zones(self, activity_id: int) -> list[dict]:
        """Get heart-rate and power zones for an activity."""
        return self._request("GET", f"/activities/{activity_id}/zones")

    def get_activity_kudoers(self, activity_id: int) -> list[dict]:
        """List athletes who kudoed an activity."""
        return self._request("GET", f"/activities/{activity_id}/kudos")

    def get_activity_comments(self, activity_id: int) -> list[dict]:
        """List comments on an activity."""
        return self._request("GET", f"/activities/{activity_id}/comments")

    # ── Streams ───────────────────────────────────────────────

    def get_activity_streams(
        self,
        activity_id: int,
        keys: list[str] | None = None,
        key_by_type: bool = True,
    ) -> dict:
        """
        Get time-series streams for an activity.

        Common keys: time, distance, latlng, altitude, velocity_smooth,
                     heartrate, cadence, watts, temp, moving, grade_smooth
        """
        if keys is None:
            keys = ["time", "distance", "heartrate", "altitude", "velocity_smooth"]
        return self._request(
            "GET",
            f"/activities/{activity_id}/streams",
            params={"keys": ",".join(keys), "key_by_type": key_by_type},
        )

    # ── Segments ──────────────────────────────────────────────

    def get_segment(self, segment_id: int) -> dict:
        """Get a segment by ID."""
        return self._request("GET", f"/segments/{segment_id}")

    def get_starred_segments(self) -> list[dict]:
        """List segments starred by the authenticated athlete."""
        return self._request("GET", "/segments/starred")

    def explore_segments(
        self,
        bounds: tuple[float, float, float, float],
        activity_type: str = "running",
    ) -> dict:
        """
        Find popular segments within a bounding box.

        bounds: (sw_lat, sw_lng, ne_lat, ne_lng)
        activity_type: 'running' or 'riding'
        """
        return self._request(
            "GET",
            "/segments/explore",
            params={
                "bounds": ",".join(str(b) for b in bounds),
                "activity_type": activity_type,
            },
        )

    # ── Segment Efforts ───────────────────────────────────────

    def get_segment_effort(self, effort_id: int) -> dict:
        """Get a single segment effort by ID."""
        return self._request("GET", f"/segment_efforts/{effort_id}")

    def get_segment_efforts(
        self,
        segment_id: int,
        start_date_local: str | None = None,
        end_date_local: str | None = None,
        per_page: int = 30,
    ) -> list[dict]:
        """List efforts on a segment, optionally filtered by date range."""
        params: dict = {"segment_id": segment_id, "per_page": per_page}
        if start_date_local:
            params["start_date_local"] = start_date_local
        if end_date_local:
            params["end_date_local"] = end_date_local
        return self._request("GET", "/segment_efforts", params=params)

    # ── Gear ──────────────────────────────────────────────────

    def get_gear(self, gear_id: str) -> dict:
        """Get equipment (shoes, bikes) by ID."""
        return self._request("GET", f"/gear/{gear_id}")

    # ── Clubs ─────────────────────────────────────────────────

    def get_club(self, club_id: int) -> dict:
        """Get a club by ID."""
        return self._request("GET", f"/clubs/{club_id}")

    def get_athlete_clubs(self) -> list[dict]:
        """List clubs the authenticated athlete belongs to."""
        return self._request("GET", "/athlete/clubs")

    def get_club_activities(self, club_id: int) -> list[dict]:
        """List recent activities by club members."""
        return self._request("GET", f"/clubs/{club_id}/activities")

    # ── Routes ────────────────────────────────────────────────

    def get_route(self, route_id: int) -> dict:
        """Get a route by ID."""
        return self._request("GET", f"/routes/{route_id}")

    def get_athlete_routes(self, athlete_id: int) -> list[dict]:
        """List routes created by an athlete."""
        return self._request("GET", f"/athletes/{athlete_id}/routes")
