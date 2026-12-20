"""A failed renderer cannot block or change the other channel's payload."""
import json
import os
from contextlib import chdir
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

import marketing_net
from test_marketing_net import ENV
from test_pnl_email import fixture


@pytest.fixture(autouse=True)
def work_dir():
    with TemporaryDirectory() as directory, chdir(directory):
        yield


@pytest.mark.parametrize("broken,renderer,healthy_file", [
    ("email", "pnl_email.chart_block", "message.png"),
    ("telegram", "marketing_net.render", "out/frozen-marketing-net-daily.json"),
])
def test_independent_preparation_and_recovery(capsys, broken, renderer, healthy_file):
    day = date(2027, 1, 5)
    report, charts = fixture(date(2027, 1, 4))
    healthy = "telegram" if broken == "email" else "email"
    with patch.dict(os.environ, ENV, clear=True), patch.object(
        marketing_net, "collect", return_value=(report, charts)
    ) as collect, patch(renderer, side_effect=RuntimeError("private provider detail")):
        assert marketing_net.main(["--daily", "--delivery-date", str(day)]) == 0
        collect.assert_called_once()
    assert "private provider detail" not in capsys.readouterr().err
    original = Path(healthy_file).read_bytes()
    assert original

    # Recover with no source credentials, and no live objects from the build.
    report.clear()
    charts.clear()
    env = dict(RESEND_API_KEY="example", TELEGRAM_BOT_TOKEN="example", MARKETING_NET_CHAT_ID="-1")
    with patch.dict(os.environ, env, clear=True), patch("marketing_net.collect") as refetch:
        with patch(renderer, side_effect=RuntimeError("still unavailable")):
            assert callable(marketing_net.snapshot_sender(healthy, day))
            with pytest.raises(RuntimeError, match="still unavailable"):
                marketing_net.snapshot_sender(broken, day)
        assert callable(marketing_net.snapshot_sender(broken, day))
        # The release must reuse the successful preflight's bytes.
        with patch(renderer, side_effect=AssertionError("rendered twice")):
            assert callable(marketing_net.snapshot_sender(broken, day))
        refetch.assert_not_called()
    assert Path(healthy_file).read_bytes() == original
    envelope = json.loads(Path("out/frozen-marketing-net-daily.json").read_text())
    body = json.loads(envelope["body"])
    assert envelope["key"] == "marketing-net/daily/2027-01-05"
    assert body["to"] == ["cherian@lascade.com"]
    # Jan 1–4 sales 12 + 30 + 20, spend 4 + 10 + 8 + 12. Apple ends Jan 3.
    assert "$28" in body["subject"]
    assert "Net · $28" in Path("message.html").read_text()
    for text in (body["text"], Path("message.html").read_text()):
        assert "App Store through Jan 3." in text
        assert "Play Store through Jan 4." in text
        assert "$0.75" in text
    assert Path("message.png").read_bytes().startswith(b"\x89PNG")
    assert Path("daily-marketing-net.png").read_bytes().startswith(b"\x89PNG")
