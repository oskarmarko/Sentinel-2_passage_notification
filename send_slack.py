#!/usr/bin/env python3
"""Post the messages that check_sentinel2.py left in outbox.json to Slack.

Runs after the workflow has pushed the preview images, so IMAGE_BASE_URL
(raw.githubusercontent.com/<repo>/<commit>/) points at images Slack can load.
"""
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUTBOX_FILE = os.path.join(HERE, "outbox.json")
BROWSER_URL = "https://browser.dataspace.copernicus.eu"


def post(webhook_url, payload):
    req = urllib.request.Request(
        webhook_url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def main():
    if not os.path.exists(OUTBOX_FILE):
        print("Nothing to send.")
        return
    with open(OUTBOX_FILE) as f:
        outbox = json.load(f)
    if not outbox:
        print("Nothing to send.")
        return

    webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    if not webhook_url:
        print("SLACK_WEBHOOK_URL not set, skipping Slack notification", file=sys.stderr)
        return
    image_base = os.environ.get("IMAGE_BASE_URL", "")

    for item in outbox:
        cloud = "unknown" if item["cloud"] is None else f"{item['cloud']}%"
        line = (
            f"\U0001f6f0\ufe0f New {item['platform']} image over Vojvodina\n"
            f"Passage {item['orbit']} | Acquired {item['date']} | *Cloud cover: {cloud}*\n"
            f"<{BROWSER_URL}|Open in Copernicus Browser>"
        )
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": line}}]
        if item.get("image") and image_base:
            blocks.append({
                "type": "image",
                "image_url": image_base + item["image"],
                "alt_text": f"{item['platform']} over Vojvodina, {item['date']}",
            })
        # unfurl_links off: no more generic Copernicus Browser preview picture.
        post(webhook_url, {
            "text": f"New {item['platform']} image over Vojvodina, cloud cover {cloud}",
            "blocks": blocks,
            "unfurl_links": False,
            "unfurl_media": False,
        })
        print(f"Sent {item['passage']}.")


if __name__ == "__main__":
    main()
