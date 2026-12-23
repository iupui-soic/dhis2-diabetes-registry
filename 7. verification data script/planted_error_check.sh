#!/bin/bash
# Does the differential test notice mistakes? Plants eight errors, one at a time,
# in a throwaway copy of the repository and runs the synthetic test on each.
# Usage: bash planted_error_check.sh /path/to/repo /path/to/independent_hourly_crosscheck.py
repo=$1; check=$2; tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
W="2. wearable script/hourly_aggregation_logic_final.py"; T="2. wearable script/threshold_step2_backfill.py"
V="4. envt/env_aggregation_logic_v2.py"; U="common/timeutil.py"
plant() { # description | file | sed expression
  rm -rf "$tmp/r"; cp -rL "$repo" "$tmp/r"; chmod -R u+w "$tmp/r"
  before=$(md5sum < "$tmp/r/$2"); sed -i "$3" "$tmp/r/$2"
  [ "$before" = "$(md5sum < "$tmp/r/$2")" ] && { echo "NOT PLANTED  $1"; return; }
  if python3 "$check" --synthetic 4 --repo "$tmp/r" --out "$tmp/o.json" >/dev/null 2>&1
  then echo "MISSED       $1"; else echo "DETECTED     $1"; fi; }
plant "sample instead of population standard deviation" "$T" 's/in values) \/ len(values)/in values) \/ (len(values) - 1)/'
plant "heart rate zero fill kept" "$W" 's/v > HEART_RATE_MIN/v >= HEART_RATE_MIN/'
plant "repeated sleep segments kept" "$W" 's/if segment in seen:/if False:/'
plant "activity steps not shared between hours" "$W" 's/value \* fraction/value/'
plant "humidity limit inclusive instead of exclusive" "$V" "s/v > thresholds\['above'\]/v >= thresholds['above']/"
plant "upper reference limit inclusive" "$T" 's/if v > high_threshold/if v >= high_threshold/'
plant "environment mean rounded to one decimal" "$V" "s/'mean': safe_round(mean, 3)/'mean': safe_round(mean, 1)/"
plant "hour boundary shifted by one minute" "$U" 's/return parse_instant(value).replace(minute=0/return (parse_instant(value) + timedelta(minutes=1)).replace(minute=0/'
