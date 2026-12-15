import os
import sys
import re
import uuid
import oci

from datetime import datetime, timezone

# ==========================================
# OCI Configuration
# ==========================================

config = {
    "user": os.environ["OCI_USER"],
    "tenancy": os.environ["OCI_TENANCY"],
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "region": os.environ["OCI_REGION"],
    "key_content": os.environ["OCI_PRIVATE_KEY"]
}

STACK_ID = os.environ["OCI_STACK_ID"]
MAX_APPLY_ATTEMPTS = 500

oci.config.validate_config(config)

client = oci.resource_manager.ResourceManagerClient(
    config,
    timeout=(10, 30)
)


def log(message):
    timestamp = datetime.now(timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    print(f"[{timestamp}] {message}", flush=True)


def get_failure_logs(job_id):
    messages = []

    # Method 1: Retrieve individual console logs
    try:
        response = (
            oci.pagination.list_call_get_all_results(
                client.get_job_logs,
                job_id
            )
        )

        for entry in response.data:
            if entry.message:
                messages.append(entry.message)

        log(f"Retrieved {len(messages)} log entries.")

    except Exception as error:
        log(
            "Console log retrieval failed: "
            + type(error).__name__
        )

    # Method 2: Retrieve complete raw logs
    try:
        response = client.get_job_logs_content(job_id)

        raw_logs = response.data.content.decode(
            "utf-8",
            errors="replace"
        )

        messages.append(raw_logs)
        log("Retrieved complete raw job logs.")

    except Exception as error:
        log(
            "Raw log retrieval failed: "
            + type(error).__name__
        )

    text = "\n".join(messages)

    # Remove terminal formatting
    text = re.sub(
        r"\x1b\[[0-?]*[ -/]*[@-~]",
        "",
        text
    )

    # Normalize whitespace and Terraform borders
    text = text.replace("│", " ")
    text = text.replace("╷", " ")
    text = text.replace("╵", " ")
    text = re.sub(r"\s+", " ", text)

    return text.lower()


def main():

    log("Starting OCI deployment check.")

    client.get_stack(STACK_ID)
    log("Stack access verified.")

    jobs = oci.pagination.list_call_get_all_results(
        client.list_jobs,
        stack_id=STACK_ID
    ).data

    terminal_states = {
        "SUCCEEDED",
        "FAILED",
        "CANCELED"
    }

    active_jobs = [
        job for job in jobs
        if job.lifecycle_state not in terminal_states
    ]

    if active_jobs:
        log("An existing job is still active.")
        log("Skipping this execution.")
        return

    apply_jobs = [
        job for job in jobs
        if job.operation == "APPLY"
    ]

    apply_jobs.sort(
        key=lambda job: job.time_created,
        reverse=True
    )

    log(f"Total previous Apply jobs: {len(apply_jobs)}")

    # Stop if any previous Apply succeeded
    if any(
        job.lifecycle_state == "SUCCEEDED"
        for job in apply_jobs
    ):
        log("SUCCESS: Stack already deployed.")
        log("No additional deployment required.")
        return

    if len(apply_jobs) >= MAX_APPLY_ATTEMPTS:
        log("Maximum Apply attempts reached.")
        sys.exit(1)

    if apply_jobs:

        latest = apply_jobs[0]

        log(
            "Previous Apply status: "
            + latest.lifecycle_state
        )

        if latest.lifecycle_state != "FAILED":
            log("Previous job requires manual review.")
            sys.exit(1)

        failure_text = get_failure_logs(latest.id)

        log(
            f"Retrieved log text length: "
            f"{len(failure_text)} characters."
        )

        if not failure_text.strip():
            log("No failure logs available.")
            log("Manual inspection required.")
            sys.exit(1)

        # Permanent errors: do not retry
        blocking_patterns = [
            r"limitexceeded",
            r"quotaexceeded",
            r"quota exceeded",
            r"service limit exceeded",
            r"notauthorized",
            r"notauthenticated",
            r"invalidparameter",
            r"authentication failed",
            r"authorization failed"
        ]

        for pattern in blocking_patterns:
            if re.search(pattern, failure_text):
                log("Non-retryable error detected.")
                log(f"Matched error pattern: {pattern}")
                sys.exit(1)

        # Temporary capacity errors
        capacity_patterns = [
            r"out of (host )?capacity",
            r"outofhostcapacity",
            r"outofcapacity",
            r"insufficient (host )?capacity",
            r"not enough (host )?capacity",
            r"capacity is (currently )?unavailable",
            r"no (available )?host capacity",
            r"no capacity available",
            r"unable to find available capacity",
            r"host capacity (is )?unavailable"
        ]

        rate_limit_patterns = [
            r"toomanyrequests",
            r"too many requests",
            r"rate limit exceeded"
        ]

        capacity_error = any(
            re.search(pattern, failure_text)
            for pattern in capacity_patterns
        )

        rate_limit_error = any(
            re.search(pattern, failure_text)
            for pattern in rate_limit_patterns
        )

        if capacity_error:
            log("Confirmed capacity error detected.")
            log("Deployment will be retried.")

        elif rate_limit_error:
            log("Previous rate-limit error detected.")
            log("Deployment will be retried.")

        else:
            log("Unrecognized deployment failure.")
            log("Inspect the failed Apply job in OCI.")
            log("No new Apply job submitted.")
            sys.exit(1)

    # Submit a new Apply job
    log("Submitting a new Resource Manager Apply job.")

    details = (
        oci.resource_manager.models.CreateJobDetails(
            stack_id=STACK_ID,
            display_name=(
                "GitHub-OCI-Retry-"
                + datetime.now(
                    timezone.utc
                ).strftime("%Y%m%d-%H%M%S")
            ),
            operation="APPLY",
            apply_job_plan_resolution=(
                oci.resource_manager.models
                .ApplyJobPlanResolution(
                    is_auto_approved=True
                )
            )
        )
    )

    response = client.create_job(
        details,
        opc_retry_token=str(uuid.uuid4()),
        retry_strategy=oci.retry.NoneRetryStrategy()
    )

    log("New Apply job submitted successfully.")
    log(f"Job status: {response.data.lifecycle_state}")
    log("Next scheduled run will check the result.")


if __name__ == "__main__":

    try:
        main()

    except oci.exceptions.ServiceError as error:

        if error.status == 429:
            log("OCI API rate limit encountered.")
            log("Waiting for next scheduled execution.")

        else:
            log(
                f"OCI error: HTTP {error.status}, "
                f"code={error.code}"
            )
            sys.exit(1)

    except Exception as error:
        log(
            f"Unexpected error: "
            f"{type(error).__name__}"
        )
        sys.exit(1)
