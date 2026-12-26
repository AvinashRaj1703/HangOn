#!/usr/bin/env python3
"""
Admin CLI for Sajag Kaimur District Police Pilot.

Commands:
  enroll       Generate a one-time 48h enrollment code for a station + officer
  list         List officers and unused enrollment codes
  approve      Approve a pending officer account
  revoke       Revoke an officer account (immediately invalidates tokens)
  totp-enable  Enable optional TOTP 2FA for an officer
  totp-disable Disable TOTP 2FA for an officer
"""
import argparse
import sys
import time

import sajag_db
from stations import DISTRICT_STATIONS, resolve_station


def _fmt_ts(ts: float) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts))


def cmd_enroll(args: argparse.Namespace) -> int:
    stn = resolve_station(args.station)
    if not stn:
        print(f"Error: Unknown station '{args.station}'. Valid IDs:")
        for s in DISTRICT_STATIONS:
            print(f"  {s['id']}  ({s['short_name']})")
        return 1

    code, expires_at = sajag_db.create_enrollment_code(args.officer, stn["id"], hours=args.hours)
    print(f"Enrollment Code Created (one-time, valid {args.hours}h):")
    print(f"  Officer ID : {args.officer.strip().upper()}")
    print(f"  Station    : {stn['id']} - {stn['name']}")
    print(f"  Code       : {code}")
    print(f"  Expires At : {_fmt_ts(expires_at)}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    officers = sajag_db.list_officers(args.status)
    print("=== Police Officers ===")
    if not officers:
        print("  (none)")
    for o in officers:
        totp = "TOTP:ON" if o["has_totp"] else "TOTP:OFF"
        print(
            f"  {o['officer_id']:14s} | {o['status']:8s} | {o['station_id']:16s} | {totp} | {o['name']} (created {_fmt_ts(o['created_at'])})"
        )

    codes = sajag_db.list_active_enrollment_codes()
    print("\n=== Active Unused Enrollment Codes ===")
    if not codes:
        print("  (none)")
    for c in codes:
        print(
            f"  #{c['id']} | {c['officer_id']:14s} | {c['station_id']:16s} | expires {_fmt_ts(c['expires_at'])}"
        )
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    ok, msg = sajag_db.approve_officer(args.officer)
    print(msg)
    return 0 if ok else 1


def cmd_revoke(args: argparse.Namespace) -> int:
    ok, msg = sajag_db.revoke_officer(args.officer)
    print(msg)
    return 0 if ok else 1


def cmd_totp_enable(args: argparse.Namespace) -> int:
    ok, secret, uri = sajag_db.set_officer_totp(args.officer, enable=True)
    if not ok:
        print(f"Officer {args.officer.strip().upper()} not found.")
        return 1
    print(f"TOTP enabled for {args.officer.strip().upper()}:")
    print(f"  Secret : {secret}")
    print(f"  URI    : {uri}")
    return 0


def cmd_totp_disable(args: argparse.Namespace) -> int:
    ok, _, _ = sajag_db.set_officer_totp(args.officer, enable=False)
    print(f"TOTP disabled for {args.officer.strip().upper()}." if ok else "Officer not found.")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Sajag Police Officer Enrollment & Approval Admin Tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enroll = sub.add_parser("enroll", help="Generate a one-time 48h enrollment code")
    p_enroll.add_argument("--station", required=True, help="Station ID or name (e.g. STN-BHABHUA)")
    p_enroll.add_argument("--officer", required=True, help="Officer PNO / Badge ID (e.g. PNO-883120)")
    p_enroll.add_argument("--hours", type=int, default=48, help="Expiry hours (default 48)")
    p_enroll.set_defaults(func=cmd_enroll)

    p_list = sub.add_parser("list", help="List officers and active enrollment codes")
    p_list.add_argument("--status", choices=["pending", "approved", "revoked"], default=None)
    p_list.set_defaults(func=cmd_list)

    p_app = sub.add_parser("approve", help="Approve a pending officer account")
    p_app.add_argument("officer", help="Officer PNO / Badge ID")
    p_app.set_defaults(func=cmd_approve)

    p_rev = sub.add_parser("revoke", help="Revoke an officer account")
    p_rev.add_argument("officer", help="Officer PNO / Badge ID")
    p_rev.set_defaults(func=cmd_revoke)

    p_te = sub.add_parser("totp-enable", help="Enable optional TOTP 2FA for an officer")
    p_te.add_argument("officer", help="Officer PNO / Badge ID")
    p_te.set_defaults(func=cmd_totp_enable)

    p_td = sub.add_parser("totp-disable", help="Disable TOTP 2FA for an officer")
    p_td.add_argument("officer", help="Officer PNO / Badge ID")
    p_td.set_defaults(func=cmd_totp_disable)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
