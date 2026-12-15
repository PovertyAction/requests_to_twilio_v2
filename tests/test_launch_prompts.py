"""`launch --yes` answers 'Send anyway?' so an operator without a terminal can send."""

import pytest

from requests_to_twilio import cli
from requests_to_twilio.flows import FlowError


@pytest.fixture
def replies_go_elsewhere(monkeypatch):
    """Point the sending number's inbound webhook at another flow."""
    monkeypatch.setattr(cli, "inbound_flow_sid", lambda client, number: "FWother")

    def unknown(client, sid):
        raise FlowError("not found")

    monkeypatch.setattr(cli, "resolve_flow", unknown)


def test_yes_sends_past_a_routing_mismatch_and_still_says_so(
    replies_go_elsewhere, capsys
):
    cli._check_inbound_routing(
        None, "FWthis", "whatsapp:+15555550100", force=False, yes=True
    )
    out = capsys.readouterr().out
    assert "go to a different flow" in out
    assert "--yes, sending anyway" in out


def test_without_yes_a_routing_mismatch_asks(replies_go_elsewhere, monkeypatch):
    monkeypatch.setattr(cli.typer, "confirm", lambda prompt: False)
    with pytest.raises(cli.typer.Exit):
        cli._check_inbound_routing(
            None, "FWthis", "whatsapp:+15555550100", force=False, yes=False
        )
