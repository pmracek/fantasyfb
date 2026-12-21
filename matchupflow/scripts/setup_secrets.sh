#!/usr/bin/env bash
# Store the ESPN cookies for the private league in the bundle's secret scope.
#
# Run after the first `databricks bundle deploy` (the bundle creates the scope), and
# again whenever ESPN logs you out and the cookies change.
#
# Find the values in your browser while signed in to fantasy.espn.com:
#   DevTools > Application (Chrome) or Storage (Safari/Firefox) > Cookies > espn.com
#   espn_s2 = long string, SWID = {GUID-IN-BRACES}
#
# Usage: scripts/setup_secrets.sh [scope]   (uses your default CLI profile, or
#        set DATABRICKS_CONFIG_PROFILE to pick another)
set -euo pipefail

SCOPE="${1:-matchupflow}"

if ! databricks secrets list-scopes --output json | grep -q "\"name\": *\"${SCOPE}\""; then
  echo "Secret scope '${SCOPE}' not found. Run 'databricks bundle deploy' first." >&2
  exit 1
fi

# The CLI prompts for each value, so they never land in your shell history.
echo "Paste the espn_s2 cookie value:"
databricks secrets put-secret "${SCOPE}" espn_s2
echo "Paste the SWID cookie value, including the braces:"
databricks secrets put-secret "${SCOPE}" swid

echo "Saved espn_s2 and swid in scope '${SCOPE}'."
