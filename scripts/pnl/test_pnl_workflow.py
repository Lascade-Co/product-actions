"""Keep manual Marketing Net email tests isolated from the daily Telegram card."""
from pathlib import Path

import yaml


def test_email_is_opt_in_on_dispatch_only():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/daily-marketing-net.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"]["schedule"] == [{"cron": "0 14 * * *"}]
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"dry_run", "email_only"}
    assert inputs["email_only"]["type"] == "boolean"
    assert inputs["email_only"]["default"] == "false"

    job = workflow["jobs"]["post"]
    # Both the cron and default manual dispatch retain the original Telegram
    # group and timeout. Only an explicit email test can take the other branch.
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert workflow["concurrency"]["group"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.email_only "
        "&& 'daily-marketing-net-email' || 'daily-marketing-net' }}"
    )
    assert job["timeout-minutes"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.email_only && 75 || 20 }}"
    )
    telegram, email = [s for s in job["steps"] if "marketing_net.py" in s.get("run", "")]
    assert telegram["if"] == "${{ !inputs.email_only }}"
    assert "--email-only" not in telegram["run"]
    assert email["if"] == "${{ github.event_name == 'workflow_dispatch' && inputs.email_only }}"
    assert "--email-only" in email["run"]
    assert "--to" not in email["run"]
    for step in (telegram, email):
        assert "inputs.dry_run" in step["run"] and "--dry-run" in step["run"]
    for key in ("RESEND_API_KEY", "MAIL_FROM"):
        assert email["env"][key] == "${{ secrets." + key + " }}"
        assert key not in telegram.get("env", {})
