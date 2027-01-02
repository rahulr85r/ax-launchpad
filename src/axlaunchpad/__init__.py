# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""AX Launchpad: test how AI agents see, understand and complete tasks on your site."""

__version__ = "0.1.1"
PROJECT_URL = "https://github.com/rahulr85r/ax-launchpad"
# The User-Agent's link by default: a page for site owners who find this traffic in their logs.
TRAFFIC_INFO_URL = "https://axlaunchpad.com/site-owners.html"
RUN_HEADER = "AX-Launchpad-Run"


def user_agent_suffix() -> str:
    """Product token added to every request. `traffic_info_url` in axl.yaml can point it at your own page
    explaining the test traffic (useful for your SOC and for the site's bot-defence team)."""
    from .config import get_config

    url = get_config().traffic_info_url or TRAFFIC_INFO_URL
    return f"AXLaunchpad/{__version__} (+{url})"


USER_AGENT_SUFFIX = f"AXLaunchpad/{__version__} (+{TRAFFIC_INFO_URL})"  # static default; prefer user_agent_suffix()
