import asyncio
import importlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from conftest import APPLE, DEV_PROJECTS, enable, new_host

from backend.core import storage
from backend.knowledge import dreaming
from neko_plugin_sdk import DigestFact, DigestItem, DigestRequest, WebhookRequest


@pytest.mark.parametrize("plugin_id", [APPLE, DEV_PROJECTS])
def test_pilot_digest_ignores_unknown_scope(root, plugin_id):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, plugin_id)
            day = "2026-12-24"
            # A newer protocol can supply a scope absent from today's SDK literal.
            request = DigestRequest("future-scope", day, day, day, include_facts=True)
            assert await plugin.collect_digest(request) is None
        finally:
            await host.close()

    asyncio.run(scenario())


def test_project_digest_facts_and_attention_dedup(root, monkeypatch):
    monkeypatch.setattr(dreaming.aux_llm, "routes", lambda: [])

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, DEV_PROJECTS)
            package = host.get(DEV_PROJECTS)
            store = importlib.import_module(
                f"{package.modules.namespace}.projects.store"
            )
            now = datetime(2026, 12, 24, tzinfo=UTC)
            day = now.date().isoformat()
            request = DigestRequest("daily", day, day, day, include_facts=True)
            offline = replace(request, scope="dreaming")
            assert await plugin.collect_digest(offline) is None

            def project(pid, *, gate=None, blockers=(), active=False, archived=False):
                return dict(
                    id=pid,
                    slug=pid,
                    title="内部项目",
                    repo_path="/private/repo",
                    archived_at=day if archived else None,
                    run_state="running" if active else "idle",
                    slots=[],
                    state=dict(
                        revision=1,
                        active_gate=gate,
                        open_blockers=list(blockers),
                        criteria=[{"verified_at": None}],
                    ),
                )

            with store.database(write=True) as db:
                store.save(db, project("in-progress", active=True))
                store.save(
                    db,
                    project(
                        "blocked-gate", gate={"status": "open", "title": "私有门禁理由"}
                    ),
                )
                store.save(
                    db, project("with-exception", blockers=[{"summary": "缺验收证据"}])
                )
                store.save(db, project("archived", archived=True))
            for scope in ("daily", "weekly", "dreaming"):
                scoped = replace(request, scope=scope)
                result = await plugin.collect_digest(scoped)
                assert isinstance(result, DigestItem)
                assert {fact.fact_id for fact in result.facts} == {
                    "active-projects",
                    "blocking-gates",
                    "sprint-load",
                }
                assert (
                    sum(len(fact.text) for fact in result.facts)
                    <= scoped.max_fact_chars
                )
                for fact in result.facts:
                    assert isinstance(fact, DigestFact)
                    assert (fact.domain, fact.sensitivity, fact.deep_link) == (
                        "dev",
                        "normal",
                        "#projects",
                    )
                    assert re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,63}", fact.fact_id)
                    assert 0 < len(fact.text) <= 120 and "\n" not in fact.text
                    assert not any(
                        text in fact.text for text in ("内部项目", "私有", "/private")
                    )
                    assert datetime.fromisoformat(fact.as_of).tzinfo is not None
                assert "3 个未归档项目" in result.facts[1].text
                assert "1 个项目有待拍板门禁" in result.facts[0].text
                assert "3 项待验收" in result.facts[2].text
                if scope != "dreaming":
                    assert result.deep_link == "#projects/blocked-gate"
                    assert result.dedup_keys == ("*",)

            for include_facts in (False, True):
                display = await plugin.collect_digest(
                    replace(request, include_facts=include_facts, max_fact_chars=0)
                )
                assert display.facts == []
            assert await plugin.collect_digest(replace(request, max_items=0)) is None
            assert not (
                await plugin.collect_digest(replace(request, include_facts=False))
            ).facts
            limited = await plugin.collect_digest(replace(offline, max_fact_chars=45))
            assert 0 < sum(len(fact.text) for fact in limited.facts) <= 45
            (signal,) = await dreaming._collect_plugin_dreaming_facts(host, offline)
            assert (
                signal["plugin_id"] == DEV_PROJECTS
                and signal["sensitivity"] == "normal"
            )
            await host.update_host_preferences(
                DEV_PROJECTS, {"digest": {"dreaming_enabled": False}}
            )
            assert await dreaming._collect_plugin_dreaming_facts(host, offline) == []

            # A legacy open digest reminder from the same plugin is suppressed;
            # another plugin's reminder, and the source reminder rows, survive.
            with storage.database() as db:
                db.execute("INSERT INTO plugins(id,enabled) VALUES('other-plugin',1)")
                for pid in (DEV_PROJECTS, "other-plugin"):
                    db.execute(
                        """INSERT INTO attention_items
                        (plugin_id,item_key,level,status,title,summary,created_at,updated_at)
                        VALUES(?, 'old-status', 'digest', 'open', '标题', '旧摘要', ?, ?)""",
                        (pid, day, day),
                    )
            display = replace(request, include_facts=False)
            cards = await host.digest_bus.briefing_sections(display, now=now)
            assert {card["plugin_id"] for card in cards} == {
                DEV_PROJECTS,
                "other-plugin",
            }
            assert [
                card["section_id"]
                for card in cards
                if card["plugin_id"] == DEV_PROJECTS
            ] == ["projects"]
            assert (
                await host.digest_bus.briefing_sections(display, now=now) == cards
            )  # cached dedup
            assert await host.digest_bus.collect(display, history_only=True) == []
            with storage.database() as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM attention_items WHERE status='open'"
                    ).fetchone()[0]
                    == 2
                )
            # Both official providers can feed the same offline report without a model call.
            health = await enable(host, APPLE)
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webhook",
                    "ingest_token": "fixture-health-webhook-token-123456789",
                    "public_base_url": "https://health.example.test",
                },
                [],
            )
            reading = {
                "schema": "neko_simple_v1",
                "date": day,
                "timezone": "UTC",
                "sleep": {
                    "start_at": "2026-12-23T23:30:00Z",
                    "end_at": "2026-12-24T06:00:00Z",
                    "total_hours": 6.5,
                },
            }
            assert (
                await health.handle_webhook(
                    WebhookRequest(
                        "ingest",
                        "POST",
                        {},
                        {},
                        json.dumps(reading).encode(),
                        None,
                    )
                )
            )["ok"]
            for plugin_id in (APPLE, DEV_PROJECTS):
                await host.update_host_preferences(
                    plugin_id, {"digest": {"dreaming_enabled": True}}
                )
            sources = await dreaming._collect_plugin_dreaming_facts(host, offline)
            with storage.database() as db:
                report = dreaming.build_dream_report(
                    db,
                    now,
                    review_data={"pending_proposals": []},
                    reclassified=[],
                    verified_lint=[],
                    conflicts_text="",
                    plugin_facts=sources,
                )
            assert {
                (group["plugin_id"], fact["domain"], fact["sensitivity"])
                for group in report["plugin_signals"]
                for fact in group["facts"]
            } == {(APPLE, "health", "personal"), (DEV_PROJECTS, "dev", "normal")}
        finally:
            await host.close()

    asyncio.run(scenario())
