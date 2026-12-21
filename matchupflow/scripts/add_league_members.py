"""Give league owners access to the MatchupFlow app.

Creates the workspace group the app shares with (default: matchupflow-league), adds
each email as a workspace user if they are not one yet, and puts them in the group.
The bundle grants that group CAN_USE on the app, so run this once before the first
`databricks bundle deploy` (it creates the group) and again whenever owners change.

Owners sign in to the app at its URL with their email. They are regular workspace
users, so if you want to keep them out of notebooks and SQL, remove the
"Workspace access" and "Databricks SQL access" entitlements from them in
Settings > Identity and access.

Usage:
    python scripts/add_league_members.py owners.txt            # one email per line
    python scripts/add_league_members.py --group my-group a@x.com b@y.com
Requires: pip install databricks-sdk, and a CLI profile for the workspace:
    databricks auth login --host https://dbc-33e4d251-df4c.cloud.databricks.com --profile matchupflow
"""

from __future__ import annotations

import argparse
import configparser
import os
import sys

from databricks.sdk import WorkspaceClient
from databricks.sdk.service import iam


def read_emails(items: list[str]) -> list[str]:
    emails: list[str] = []
    for item in items:
        if os.path.isfile(item):
            with open(item) as f:
                emails += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        else:
            emails.append(item.strip())
    return sorted({e.lower() for e in emails})


WORKSPACE_HOST = "https://dbc-33e4d251-df4c.cloud.databricks.com"


def profile_for_host(host: str) -> str | None:
    """Name of the ~/.databrickscfg profile that points at host, if there is one."""
    cfg = configparser.ConfigParser()
    cfg.read(os.path.expanduser(os.environ.get("DATABRICKS_CONFIG_FILE", "~/.databrickscfg")))
    want = host.rstrip("/").lower()
    for name in [cfg.default_section, *cfg.sections()]:
        if cfg.get(name, "host", fallback="").rstrip("/").lower() == want:
            return name
    return None


def workspace_client(profile: str | None, host: str) -> WorkspaceClient:
    """Connect to the MatchupFlow workspace and refuse to touch any other one."""
    profile = profile or profile_for_host(host)
    if not profile:
        sys.exit(
            f"No Databricks CLI profile for {host}. Run:\n"
            f"  databricks auth login --host {host} --profile matchupflow\n"
            "then rerun with --profile matchupflow."
        )
    w = WorkspaceClient(profile=profile)
    if w.config.host.rstrip("/").lower() != host.rstrip("/").lower():
        sys.exit(f"Profile {profile!r} points at {w.config.host}, not {host}. Pick another --profile.")
    return w


def main() -> int:
    p = argparse.ArgumentParser(description="Add league owners to the MatchupFlow app group")
    p.add_argument("emails", nargs="*", help="emails, or files with one email per line")
    p.add_argument("--group", default="matchupflow-league")
    p.add_argument(
        "--profile",
        default=os.environ.get("DATABRICKS_CONFIG_PROFILE"),
        help="CLI profile (default: $DATABRICKS_CONFIG_PROFILE, else the profile for --host)",
    )
    p.add_argument("--host", default=WORKSPACE_HOST, help="workspace the app lives in")
    args = p.parse_args()

    w = workspace_client(args.profile, args.host)
    print(f"Using {w.config.host} (profile {w.config.profile})")

    groups = list(w.groups.list(filter=f'displayName eq "{args.group}"'))
    if groups:
        group = groups[0]
    else:
        group = w.groups.create(display_name=args.group)
        print(f"Created group {args.group}")

    member_ids = {m.value for m in (w.groups.get(group.id).members or [])}
    to_add = []
    for email in read_emails(args.emails):
        users = list(w.users.list(filter=f'userName eq "{email}"'))
        user = users[0] if users else w.users.create(user_name=email)
        if not users:
            print(f"Added workspace user {email}")
        if user.id not in member_ids:
            to_add.append(iam.ComplexValue(value=user.id))
            print(f"Adding {email} to {args.group}")

    if to_add:
        w.groups.patch(
            group.id,
            operations=[iam.Patch(op=iam.PatchOp.ADD, path="members", value=[m.as_dict() for m in to_add])],
            schemas=[iam.PatchSchema.URN_IETF_PARAMS_SCIM_API_MESSAGES_2_0_PATCH_OP],
        )
    print(f"{args.group} has {len(member_ids) + len(to_add)} members.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
