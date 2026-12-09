"""MCP tool definitions shared across the Agent MCP Hub (v5 / HUBSPAWN1209)."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from dispatcher import WorkerDispatcher
from hub_db import HubDB


def register_hub_tools(mcp: MCPServer, db: HubDB, dispatcher: WorkerDispatcher) -> None:
    """Attach all Agent MCP Hub tools to an MCPServer instance."""

    @mcp.tool()
    def hub_status() -> dict[str, Any]:
        """Get an overview of all registered agents, CLI worker availability, active tasks, and shared state keys."""
        agents = db.list_agents()
        avail_cli = dispatcher.available_cli_agents()
        for a in agents:
            if a["runner"] == "cli":
                a["cli_installed"] = a["name"] in avail_cli
        return {
            "agents": agents,
            "available_cli_workers": sorted(avail_cli.keys()),
            "active_tasks": db.list_tasks(status="running", limit=15),
            "queued_tasks": db.list_tasks(status="queued", limit=15),
            "recent_messages": db.read_messages(limit=5),
            "shared_state_keys": [s["key"] for s in (db.get_shared_state() or [])],  # type: ignore[union-attr]
            "spawn_enabled": dispatcher.spawner.is_spawn_enabled(),
            "spawn_claude_enabled": dispatcher.spawner.is_claude_spawn_enabled(),
            "spawn_environments": [e["name"] for e in dispatcher.spawner.list_environments()],
        }

    @mcp.tool()
    def register_agent(
        name: str,
        role: str = "",
        strengths: list[str] | None = None,
        display_name: str = "",
    ) -> dict[str, Any]:
        """Register or check in an agent (e.g. muse, grokbot, claude-desktop, antigravity) on the shared hub."""
        return db.register_agent(
            name=name,
            role=role,
            strengths=strengths,
            display_name=display_name or None,
        )

    @mcp.tool()
    def post_message(
        sender: str,
        body: str,
        recipient: str = "all",
        channel: str = "general",
        task_id: int | None = None,
        status_tag: str = "info",
    ) -> dict[str, Any]:
        """Post a message to the shared agent message board.

        Use channel='facts' for clean, neutral status records (e.g. item status, owner, completed outputs)
        and channel='general' for coding/worker coordination.
        status_tag: info, request, handoff, needs_input, ready_for_review, done, blocked.
        """
        return db.post_message(
            sender=sender,
            body=body,
            recipient=recipient,
            channel=channel,
            task_id=task_id,
            status_tag=status_tag,
        )

    @mcp.tool()
    def read_messages(
        channel: str = "",
        recipient: str = "",
        since_id: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Read records from the shared board. Filter by channel (e.g. 'facts', 'general'), recipient, or since_id."""
        msgs = db.read_messages(
            channel=channel or None,
            recipient=recipient or None,
            since_id=since_id,
            limit=limit,
        )
        return {
            "count": len(msgs),
            "messages": msgs,
        }

    @mcp.tool()
    async def create_task(
        title: str,
        description: str,
        assigned_to: str = "auto",
        created_by: str = "orchestrator",
        priority: str = "normal",
        repo_path: str = "",
        use_worktree: bool = False,
        auto_dispatch: bool = True,
        eta_minutes: float = 0,
    ) -> dict[str, Any]:
        """Create a task on the hub.

        eta_minutes: your estimate of the run time. The hub stops the run at 3x the estimate
        (at least ETA + 20 min, at most 4 h). Poll with task_progress (cheap) instead of
        wait_for_tasks for long runs.

        If assigned_to is a CLI worker ('antigravity', 'claude-code', 'codex', 'gemini-cli') or 'auto',
        and auto_dispatch is True, the hub launches it immediately in the background.
        If assigned_to is a GUI/mobile agent ('muse', 'grokbot', 'claude-desktop'),
        it stays queued for that agent to claim and complete.
        """
        task = db.create_task(
            title=title,
            description=description,
            assigned_to=assigned_to,
            created_by=created_by,
            priority=priority,
            repo_path=repo_path or None,
            use_worktree=use_worktree,
        )
        dispatcher.set_eta(int(task["id"]), eta_minutes)
        dispatch_info: dict[str, Any] = {"dispatched": False}
        if auto_dispatch:
            dispatch_info = dispatcher.schedule_task(int(task["id"]))
        return {
            "task": db.get_task(int(task["id"])),
            "dispatch": dispatch_info,
        }

    @mcp.tool()
    async def dispatch_parallel(
        tasks: list[dict[str, Any]],
        created_by: str = "orchestrator",
    ) -> dict[str, Any]:
        """Launch multiple tasks simultaneously across different models to spread usage and work in parallel.

        Each item in `tasks` should have:
          - title (str)
          - description (str)
          - assigned_to (str, optional, default 'auto' — e.g. 'antigravity', 'claude-code', 'codex', 'muse', 'grokbot')
          - repo_path (str, optional)
          - use_worktree (bool, optional — set True when multiple agents edit the same git repo)
          - eta_minutes (number, optional — expected run time; sets the hard stop at 3x)
        """
        created: list[dict[str, Any]] = []
        for item in tasks:
            t = db.create_task(
                title=str(item.get("title", "Untitled Task")),
                description=str(item.get("description", "")),
                assigned_to=str(item.get("assigned_to", "auto")),
                created_by=created_by,
                priority=str(item.get("priority", "normal")),
                repo_path=item.get("repo_path") or None,
                use_worktree=bool(item.get("use_worktree", False)),
            )
            dispatcher.set_eta(int(t["id"]), float(item.get("eta_minutes") or 0))
            info = dispatcher.schedule_task(int(t["id"]))
            created.append({"task_id": t["id"], "title": t["title"], "assigned_to": t["assigned_to"], **info})
        return {
            "launched_count": len(created),
            "task_ids": [c["task_id"] for c in created],
            "tasks": created,
        }

    @mcp.tool()
    async def wait_for_tasks(
        task_ids: list[int],
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        """Wait for one or more parallel tasks to finish and return their structured results together."""
        results = await dispatcher.wait_for_tasks(task_ids, timeout_seconds=timeout_seconds)
        return {
            "tasks": results,
        }

    @mcp.tool()
    def task_progress(task_ids: list[int]) -> dict[str, Any]:
        """Cheap status for polling long tasks: status, elapsed_min, eta_minutes, timeout_s, and output preview."""
        return {
            "tasks": dispatcher.progress(task_ids),
        }

    @mcp.tool()
    async def cancel_task(task_id: int, reason: str = "cancelled by request") -> dict[str, Any]:
        """Cancel a queued or running task and stop its worker process tree."""
        return await dispatcher.cancel(task_id, reason=reason)

    @mcp.tool()
    async def spawn_session(
        caller: str,
        agent: str,
        environment: str,
        title: str,
        prompt: str,
        eta_minutes: float = 15,
        parent_task_id: int | None = None,
    ) -> dict[str, Any]:
        """Start an isolated worker session in a named environment from environments.yaml.

        Runs in its own worker process separate from the agent's regular queue slot.
        Gated by shared_state HUB_SPAWN_ENABLED (default false), per-caller and global limits,
        and HUB_SPAWN_CLAUDE (default false for claude-code).
        """
        return await dispatcher.spawn_session(
            caller=caller,
            agent=agent,
            environment=environment,
            title=title,
            prompt=prompt,
            eta_minutes=eta_minutes,
            parent_task_id=parent_task_id,
        )

    @mcp.tool()
    def session_status(id: int) -> dict[str, Any]:
        """Get status, timing, exit code, and output preview for a spawned session."""
        return dispatcher.session_status(id)

    @mcp.tool()
    async def cancel_session(id: int, reason: str = "cancelled by request") -> dict[str, Any]:
        """Cancel a queued or running spawned session and stop its process tree (reuses cancel_task)."""
        return await dispatcher.cancel(id, reason=reason)

    @mcp.tool()
    def get_task(task_id: int) -> dict[str, Any]:
        """Get full details, output, worktree branch, and run logs for a specific task."""
        task = db.get_task(task_id)
        if not task:
            return {"error": f"Task #{task_id} not found"}
        return task

    @mcp.tool()
    def list_tasks(
        status: str = "",
        assigned_to: str = "",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """List tasks on the hub, optionally filtered by status (queued, running, completed, failed) or agent."""
        return db.list_tasks(
            status=status or None,
            assigned_to=assigned_to or None,
            limit=limit,
        )

    @mcp.tool()
    def claim_task(agent_name: str, task_id: int | None = None) -> dict[str, Any]:
        """Claim the next queued task assigned to this agent (for GUI/mobile agents like Muse, Grokbot, Claude Desktop)."""
        task = db.claim_task(agent_name=agent_name, task_id=task_id)
        if not task:
            return {"claimed": False, "message": f"No queued tasks found for {agent_name}"}
        db.post_message(
            sender=agent_name,
            recipient=task["created_by"],
            task_id=int(task["id"]),
            status_tag="started",
            body=f"Claimed Task #{task['id']}: {task['title']}",
        )
        return {"claimed": True, "task": task}

    @mcp.tool()
    def complete_task(
        task_id: int,
        agent_name: str,
        result: str,
        status: str = "completed",
    ) -> dict[str, Any]:
        """Submit the final result for a task and post a completion notice to the message board."""
        updated = db.complete_task(task_id=task_id, agent_name=agent_name, result=result, status=status)
        if not updated:
            return {"error": f"Task #{task_id} not found"}
        db.post_message(
            sender=agent_name,
            recipient=updated["created_by"],
            task_id=task_id,
            status_tag="done" if status == "completed" else status,
            body=f"Task #{task_id} ({updated['title']}) marked `{status}`:\n{result[:500]}",
        )
        return updated

    @mcp.tool()
    def set_shared_state(key: str, value: str, updated_by: str = "agent") -> dict[str, Any]:
        """Store a compact shared fact, status, or decision so all agents stay in sync."""
        return db.set_shared_state(key=key, value=value, updated_by=updated_by)

    @mcp.tool()
    def get_shared_state(key: str = "") -> Any:
        """Read one key or all keys from shared hub memory."""
        res = db.get_shared_state(key=key or None)
        if res is None:
            return {"error": f"Key '{key}' not found"}
        return res

    @mcp.tool()
    def mark_agent_rate_limited(
        agent_name: str,
        cooldown_minutes: int = 15,
        reason: str = "Manual cooldown",
    ) -> dict[str, Any]:
        """Put an agent on cooldown so 'auto' routing spreads work to other models."""
        return db.mark_rate_limited(agent_name, cooldown_minutes=cooldown_minutes, reason=reason)

    @mcp.tool()
    def clear_agent_rate_limit(agent_name: str) -> dict[str, Any]:
        """Clear a rate-limit cooldown so the agent can receive auto-routed work again."""
        return db.clear_rate_limit(agent_name)
