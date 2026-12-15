"""Hermetic tests for CDP-attach mode + the egress guard in src.browser.

NO real browser, NO network. `classify_egress` is a pure function; the attach-mode
`close()` behaviour is checked with fakes so it must not touch a real context/browser.
"""
from __future__ import annotations

from unittest import mock

from src.browser import Browser, classify_egress


# --- classify_egress: datacenter / VPN orgs -> True ---------------------------
def test_warp_flag_forces_datacenter():
    assert classify_egress("AS24560 Bharti Airtel", warp=True) is True
    assert classify_egress("", warp=True) is True


def test_datacenter_orgs_detected():
    datacenter_orgs = [
        "AS13335 Cloudflare, Inc.",
        "Cloudflare WARP",
        "AS16509 Amazon.com, Inc.",
        "AWS EC2 (us-east-1)",
        "Google LLC",
        "Google Cloud Platform",
        "AS15169 GCP",
        "Microsoft Corporation",
        "Microsoft Azure",
        "DigitalOcean, LLC",
        "OVH SAS",
        "Hetzner Online GmbH",
        "Linode",
        "Vultr Holdings",
        "Oracle Cloud",
        "M247 Europe SRL",
        "Datacamp Limited",
        "Choopa, LLC",
        "Leaseweb USA",
    ]
    for org in datacenter_orgs:
        assert classify_egress(org, warp=False) is True, org


def test_case_insensitive_matching():
    assert classify_egress("DIGITALOCEAN, LLC", warp=False) is True
    assert classify_egress("hetzner online gmbh", warp=False) is True


# --- classify_egress: residential ISPs -> False -------------------------------
def test_residential_isps_pass():
    residential_orgs = [
        "AS24560 Bharti Airtel Ltd.",
        "AS55836 Reliance Jio Infocomm Limited",
        "Jio",
        "Comcast Cable Communications",
        "AS7922 Comcast",
        "BSNL",
        "",
    ]
    for org in residential_orgs:
        assert classify_egress(org, warp=False) is False, org


# --- attach-mode close() must NOT tear down the human's Chrome ----------------
def test_close_in_attach_mode_does_not_close_context_or_browser():
    b = Browser({"attach_cdp": True})
    b._pw = mock.Mock()
    b._browser = mock.Mock()
    b.context = mock.Mock()
    b.page = mock.Mock()

    b.close()

    b.context.close.assert_not_called()
    b._browser.close.assert_not_called()
    b._pw.stop.assert_called_once()


def test_close_in_launch_mode_closes_everything():
    b = Browser({})  # attach_cdp defaults to False
    b._pw = mock.Mock()
    b._browser = mock.Mock()
    b.context = mock.Mock()
    b.page = mock.Mock()

    b.close()

    b.context.close.assert_called_once()
    b._browser.close.assert_called_once()
    b._pw.stop.assert_called_once()
