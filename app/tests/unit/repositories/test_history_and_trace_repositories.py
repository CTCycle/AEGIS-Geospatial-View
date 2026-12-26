from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
import sqlalchemy
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.contracts.events import RunEventCreate, RunEventType, RunEventVisibility
from server.repositories import agent_runs
from server.repositories.agent_run_events import AgentRunEventRepository
from server.repositories.agent_runs import AgentRunRepository
from server.repositories.chat_history import ChatHistoryRepository
from server.repositories.conversations import ConversationRepository
from server.repositories.schemas.models import Base


###############################################################################
class _InMemoryBackend:
    db_path = None

    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.engine = sqlalchemy.create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        self.session = sessionmaker(bind=self.engine, future=True)


###############################################################################
def _backend() -> _InMemoryBackend:
    backend = _InMemoryBackend()
    Base.metadata.create_all(backend.engine)
    return backend


###############################################################################
def test_history_search_is_scoped_bounded_and_deterministic() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    history = ChatHistoryRepository(backend)
    first = conversations.create_conversation("Rome planning")
    second = conversations.create_conversation("Other")
    history.append_message(
        conversation_id=first.id,
        role="user",
        content="Show parks near Rome and keep the original place name.",
    )
    history.append_message(
        conversation_id=first.id,
        role="assistant",
        content="Rome parks are ready.",
    )
    history.append_message(
        conversation_id=first.id,
        role="user",
        content="Now compare Rome flood observations.",
    )
    history.append_message(
        conversation_id=second.id,
        role="user",
        content="Rome must not leak across conversations.",
    )

    page = history.search_conversation_history(
        first.id,
        "rome",
        limit=1,
    )
    assert [item["turn_index"] for item in page["messages"]] == [1]
    assert page["pagination"]["next_cursor"] == "1"
    assert page["messages"][0]["excerpt"].startswith("Show parks")

    second_page = history.search_conversation_history(
        first.id,
        "rome",
        cursor=page["pagination"]["next_cursor"],
        limit=10,
    )
    assert [item["turn_index"] for item in second_page["messages"]] == [2, 3]
    assert all(item["conversation_id"] == first.id for item in second_page["messages"])

    before_current = history.search_conversation_history(
        first.id,
        "rome",
        before_turn_index=3,
        limit=10,
    )
    assert [item["turn_index"] for item in before_current["messages"]] == [1, 2]


###############################################################################
def test_context_history_is_a_newest_text_window_in_chronological_order() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    history = ChatHistoryRepository(backend)
    conversation = conversations.create_conversation("Context")
    other = conversations.create_conversation("Other")
    for index in range(5):
        history.append_message(
            conversation_id=conversation.id,
            role="user" if index % 2 == 0 else "assistant",
            content=f"message {index}",
            request_id=f"req-{index}",
            map_session={"session_id": "heavy"},
        )
    history.append_message(conversation_id=other.id, role="user", content="elsewhere")

    window = history.list_context_messages(conversation.id, limit=3)

    assert history.count_messages(conversation.id) == 5
    assert [item["content"] for item in window] == [
        "message 2",
        "message 3",
        "message 4",
    ]
    assert window[0]["request_id"] == "req-2"
    assert set(window[0]) == {"id", "turn_index", "request_id", "role", "content"}


###############################################################################
def test_message_headers_exclude_heavy_payload_columns_and_keep_order() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    history = ChatHistoryRepository(backend)
    conversation = conversations.create_conversation("Headers")
    history.append_message(
        conversation_id=conversation.id, role="user", content="Show Rome"
    )
    history.append_message(
        conversation_id=conversation.id,
        role="assistant",
        content="Done",
        structured_payload={"big": "x" * 1000},
        tool_payload={"calls": []},
        map_session={"overlays": []},
    )

    headers = history.list_message_headers(conversation_id=conversation.id)

    assert [(item["role"], item["content"]) for item in headers] == [
        ("user", "Show Rome"),
        ("assistant", "Done"),
    ]
    assert all(set(item) == {"role", "content", "created_at"} for item in headers)


###############################################################################
def test_latest_user_event_walks_back_through_matching_user_events_only() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    events = AgentRunEventRepository(backend)
    runs = AgentRunRepository(backend, event_repository=events)
    conversation = conversations.create_conversation("Latest")
    run = runs.create_run(conversation.id, "request", "request")

    def append(event_type: RunEventType, visibility: RunEventVisibility) -> int:
        return events.append_event(
            RunEventCreate(
                conversation_id=conversation.id,
                run_id=run.run_id,
                run_version=1,
                type=event_type,
                visibility=visibility,
                payload={"kind": event_type.value},
            )
        ).sequence

    first = append(RunEventType.COMPLETED, RunEventVisibility.USER)
    append(RunEventType.PROGRESS, RunEventVisibility.USER)
    last = append(RunEventType.COMPLETED, RunEventVisibility.USER)
    append(RunEventType.COMPLETED, RunEventVisibility.INTERNAL)
    wanted = frozenset({RunEventType.COMPLETED})

    newest = events.get_latest_user_event(run.run_id, types=wanted)
    assert newest is not None and newest.sequence == last
    older = events.get_latest_user_event(run.run_id, types=wanted, before_sequence=last)
    assert older is not None and older.sequence == first
    assert (
        events.get_latest_user_event(run.run_id, types=wanted, before_sequence=first)
        is None
    )


###############################################################################
def test_run_control_is_one_fresh_query_that_never_scans_events() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    events = AgentRunEventRepository(backend)
    runs = AgentRunRepository(backend, event_repository=events)
    conversation = conversations.create_conversation("Control")
    run = runs.create_run(conversation.id, "request", "request")
    for sequence in range(20):
        events.append_event(
            RunEventCreate(
                conversation_id=conversation.id,
                run_id=run.run_id,
                run_version=1,
                type=RunEventType.TRACE,
                visibility=RunEventVisibility.INTERNAL,
                payload={"kind": "tool_result", "sequence": sequence},
            )
        )
    statements: list[str] = []
    sqlalchemy.event.listen(
        backend.engine,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_rest: statements.append(statement),
    )

    control = runs.get_run_control(run.run_id)
    assert control is not None
    assert (control.active_run_version, control.cancel_requested_at) == (1, None)
    assert len(statements) == 1
    assert "agent_run_events" not in statements[0]

    runs.request_cancel_once(run.run_id)
    cancelled = runs.get_run_control(run.run_id)
    assert cancelled is not None and cancelled.cancel_requested_at is not None
    assert runs.get_run_control("run_missing") is None


###############################################################################
def test_conversation_page_searches_original_messages_and_uses_keyset_cursor() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    history = ChatHistoryRepository(backend)
    first = conversations.create_conversation("First")
    second = conversations.create_conversation("Second")
    third = conversations.create_conversation("Third")
    history.append_message(
        conversation_id=second.id,
        role="user",
        content="A unique hydrograph request",
    )

    page = conversations.list_conversation_page(limit=2)
    assert len(page["conversations"]) == 2
    assert page["pagination"]["next_cursor"]
    next_page = conversations.list_conversation_page(
        cursor=page["pagination"]["next_cursor"],
        limit=2,
    )
    listed = [item["conversation_id"] for item in page["conversations"]]
    listed.extend(item["conversation_id"] for item in next_page["conversations"])
    assert set(listed) == {first.id, second.id, third.id}

    searched = conversations.list_conversation_page(query="hydrograph")
    assert [item["conversation_id"] for item in searched["conversations"]] == [
        second.id
    ]


###############################################################################
# SQLite writes server defaults as "10:00:00" and bound values as
# "10:00:00.000000"; one column holds both.
STORED_TIMES = [
    "2026-12-01 10:00:00",
    "2026-12-01 10:00:00",
    "2026-12-01 10:00:00.000000",
    "2026-12-01 10:00:00.250000",
    "2026-12-01 10:00:01",
    "2026-12-01 10:00:01.000000",
]


###############################################################################
def _walk(page_at: Callable[[str | None], dict[str, Any]], key: str) -> list[str]:
    listed: list[str] = []
    cursor: str | None = None
    for _ in range(2 * len(STORED_TIMES)):
        page = page_at(cursor)
        listed.extend(item[key] for item in next(iter(page.values())))
        cursor = page["next_cursor"]
        if cursor is None:
            return listed
    raise AssertionError(f"paging never ended: {listed}")


###############################################################################
def test_conversation_pages_list_every_conversation_once() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    created = [conversations.create_conversation(None).id for _ in STORED_TIMES]
    with backend.engine.begin() as connection:
        for identifier, stored in zip(created, STORED_TIMES, strict=True):
            connection.exec_driver_sql(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (stored, identifier),
            )

    listed = _walk(
        lambda cursor: conversations.list_conversation_page(cursor=cursor, limit=1),
        "conversation_id",
    )

    assert sorted(listed) == sorted(created)
    assert set(listed[:2]) == set(created[4:])
    assert listed[2] == created[3]


###############################################################################
def test_run_pages_list_every_run_once() -> None:
    backend = _backend()
    runs = AgentRunRepository(backend)
    conversation = ConversationRepository(backend).create_conversation(None)
    created: list[str] = []
    for stored in STORED_TIMES:
        run_id = runs.create_run(conversation.id, "request", "request").run_id
        created.append(run_id)
        with backend.engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE agent_runs SET created_at = ?, state = 'completed', "
                "active_slot = NULL WHERE id = ?",
                (stored, run_id),
            )

    listed = _walk(
        lambda cursor: runs.list_runs_for_conversation(
            conversation.id, cursor=cursor, limit=1
        ),
        "run_id",
    )

    assert sorted(listed) == sorted(created)
    assert set(listed[:2]) == set(created[4:])
    assert listed[2] == created[3]


###############################################################################
def test_run_trace_is_paged_and_redacts_secrets_and_reasoning() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    runs = AgentRunRepository(backend)
    events = AgentRunEventRepository(backend)
    conversation = conversations.create_conversation("Trace")
    run = runs.create_run(conversation.id, "trace request", "trace request")
    events.append_event(
        RunEventCreate(
            conversation_id=conversation.id,
            run_id=run.run_id,
            run_version=1,
            type=RunEventType.TRACE,
            visibility=RunEventVisibility.INTERNAL,
            payload={
                "kind": "tool_result",
                "tool": "search",
                "api_key": "must-not-leak",
                "nested": {"reasoning": "hidden text", "count": 2},
            },
        )
    )
    events.append_event(
        RunEventCreate(
            conversation_id=conversation.id,
            run_id=run.run_id,
            run_version=1,
            type=RunEventType.PROGRESS,
            payload={"stage": "completed"},
        )
    )

    page = runs.read_trace(conversation.id, run.run_id, limit=1)
    assert len(page["events"]) == 1
    assert page["pagination"]["next_cursor"] == "1"
    payload = page["events"][0]["payload"]
    assert payload["kind"] == "tool_result"
    assert "api_key" not in payload
    assert "reasoning" not in payload["nested"]
    assert page["events"][0]["kind"] == "tool_result"

    remaining = runs.get_run_trace(
        conversation.id,
        run.run_id,
        cursor=page["pagination"]["next_cursor"],
        limit=10,
    )
    assert [event["sequence"] for event in remaining["events"]] == [2]


###############################################################################
def test_run_summary_page_supports_request_search() -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    runs = AgentRunRepository(backend)
    conversation = conversations.create_conversation("Runs")
    runs.create_run(conversation.id, "find rivers", "find rivers")
    page = runs.list_run_summaries(conversation.id, query="rivers")
    assert len(page["runs"]) == 1
    assert page["runs"][0]["original_request"] == "find rivers"


###############################################################################
def test_latest_task_state_is_read_without_decoding_older_checkpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _backend()
    conversations = ConversationRepository(backend)
    runs = AgentRunRepository(backend)
    events = AgentRunEventRepository(backend)
    conversation = conversations.create_conversation("Checkpoints")
    run = runs.create_run(conversation.id, "map rivers", "map rivers")
    for iteration in range(1, 21):
        events.append_event(
            RunEventCreate(
                conversation_id=conversation.id,
                run_id=run.run_id,
                run_version=1,
                type=RunEventType.CHECKPOINT,
                visibility=RunEventVisibility.INTERNAL,
                payload={
                    "payload": {
                        "run_state": {"task_state": {"current_iteration": iteration}}
                    }
                },
            )
        )
    read: list[object] = []
    decode = agent_runs._json_object
    monkeypatch.setattr(
        agent_runs, "_json_object", lambda value: read.append(value) or decode(value)
    )

    assert runs.get_task_state(run.run_id) == {"current_iteration": 20}
    assert len(read) == 1
