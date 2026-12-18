"""
The health check's canary question: the newest open yes/no question in Metaculus's bot testing
area, printed as a URL for run_bot.py. Picked at run time because Metaculus replaces the area's
questions now and then (the old fixed one, 43327, was deleted in December 2026). Read-only.

Usage: uv run python canary_question.py
"""
from __future__ import annotations

import os
import sys

import dotenv
import requests

dotenv.load_dotenv()


def main() -> None:
    response = requests.get(
        "https://www.metaculus.com/api/posts/",
        headers={"Authorization": f"Token {os.environ['METACULUS_TOKEN']}"},
        params={"tournaments": "bot-testing-area", "statuses": "open", "forecast_type": "binary",
                "order_by": "-published_at", "limit": 1},
        timeout=30,
    )
    response.raise_for_status()
    posts = response.json().get("results") or []
    if not posts:
        sys.exit("No open yes/no question in the bot testing area")
    print(f"https://www.metaculus.com/questions/{posts[0]['id']}/")


if __name__ == "__main__":
    main()
