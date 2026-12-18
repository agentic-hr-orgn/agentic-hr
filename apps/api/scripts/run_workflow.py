"""
CLI Test Runner for Relocated Sample Temporal Workflow.

Executes `SampleOnboardingWorkflow` against an ephemeral test-only Temporal Worker
(connecting to the local Temporal server or falling back to `start_time_skipping()`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [workflow-runner] %(message)s",
)
logger = logging.getLogger("agentic_hr.run_workflow")


async def run_sample_workflow(
    candidate_name: str = "Alex Mercer",
    candidate_email: str | None = None,
) -> dict[str, object]:
    api_root = Path(__file__).resolve().parents[1]
    if str(api_root) not in sys.path:
        sys.path.insert(0, str(api_root))

    from temporalio.client import Client
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from app.core.config import settings
    from app.core.dev_identities import get_candidate1_email
    from tests.support.demo_workflows import (
        SampleOnboardingWorkflow,
        register_demo_workflows,
    )

    resolved_email = candidate_email or get_candidate1_email()
    workflow_id = f"sample-onboarding-{uuid.uuid4().hex[:8]}"
    task_queue = f"demo-onboarding-{uuid.uuid4().hex[:8]}"

    try:
        logger.info(f"Connecting to Temporal development server at {settings.TEMPORAL_ADDRESS}...")
        client = await Client.connect(settings.TEMPORAL_ADDRESS)
        env = WorkflowEnvironment.from_client(client)
    except Exception:
        logger.info("Local Temporal server unavailable; starting in-process time-skipping env...")
        env = await WorkflowEnvironment.start_time_skipping()

    async with (
        env,
        Worker(
            env.client,
            **register_demo_workflows({"task_queue": task_queue}),
        ),
    ):
        logger.info(f"Starting workflow '{workflow_id}' on task queue '{task_queue}'...")
        result = await env.client.execute_workflow(
            SampleOnboardingWorkflow.run,
            args=[candidate_name, resolved_email],
            id=workflow_id,
            task_queue=task_queue,
        )

    logger.info("----------------------------------------------------------------------")
    logger.info("TEMPORAL WORKFLOW EXECUTION COMPLETED")
    logger.info(f"Workflow ID: {workflow_id}")
    logger.info(f"Result:\n{json.dumps(result, indent=2)}")
    logger.info("----------------------------------------------------------------------")
    return dict(result)


def main() -> None:
    asyncio.run(run_sample_workflow())


if __name__ == "__main__":
    main()
