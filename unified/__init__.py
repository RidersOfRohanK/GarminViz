# The unified layer: read-only views that join the Strava and Garmin lanes.
#
# This package owns no raw data and writes no Parquet. Neither lane knows it
# exists, which is deliberate — a stale Garmin export cannot corrupt the Strava
# lane, and either lane can be rebuilt from raw independently.
