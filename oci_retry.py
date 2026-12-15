import os
import sys
import re
import uuid
import oci

from datetime import datetime, timezone

# Oracle Cloud authentication
config = {
    "user": os.environ["OCI_USER"],
    "tenancy": os.environ["OCI_TENANCY"],
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "region": os.environ["OCI_REGION"],
    "key_content": os.environ["OCI_PRIVATE_KEY"]
}

stack_id = os.environ["OCI_STACK_ID"]

# Safety limit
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


def main():
    log("Starting OCI deployment check.")

    # Verify stack access
    client.get_stack(stack_id)
    log("Stack access verified.")

    # Retrieve all existing jobs
    jobs = oci.pagination.list_call_get_all_results(
        client.list_jobs,
        stack_id=stack_id
    ).data

    # Do not submit a job while another is active
    terminal_states = {
        "SUCCEEDED", "FAILED", "CANCELED"
    }

    active_jobs = [
        job for job in jobs
        if job.lifecycle_state not in terminal_states
    ]

    if active_jobs:
        log("Existing job is still active.")
        log("Skipping this execution.")
        return

    # Find previous Apply jobs
    apply_jobs = [
        job for job in jobs
        if job.operation == "APPLY"
    ]

    apply_jobs.sort(
        key=lambda job: job.time_created,
        reverse=True
    )

    # Stop if deployment has already succeeded
    if any(
        job.lifecycle_state == "SUCCEEDED"
        for job in apply_jobs
    ):
        log("SUCCESS: Stack already deployed.")
        log("No further Apply jobs will be submitted.")
        return

    # Limit total automatic retry attempts
    if len(apply_jobs) >= MAX_APPLY_ATTEMPTS:
        log("Maximum Apply attempts reached.")
        sys.exit(1)

    # Inspect the latest failure
    if apply_jobs:
        latest = apply_jobs[0]

        log(
            "Previous Apply status: "
            + latest.lifecycle_state
        )

        if latest.lifecycle_state != "FAILED":
            log("Previous job was not a capacity failure.")
            log("Manual inspection required.")
            sys.exit(1)

        response = (
            oci.pagination.list_call_get_all_results(
                client.get_job_logs,
                latest.id
            )
        )

        failure_text = str(
            oci.util.to_dict(response.data)
        )

        # Do not retry configuration or quota errors
        blocking_pattern = (
            r"LimitExceeded|QuotaExceeded|"
            r"NotAuthorized|NotAuthenticated|"
            r"InvalidParameter"
        )

        if re.search(
            blocking_pattern,
            failure_text,
            re.IGNORECASE
        ):
            log("Configuration or quota error detected.")
            log("Review Oracle Resource Manager logs.")
            sys.exit(1)

        # Only retry recognized temporary failures
        retry_pattern = (
            r"out of host capacity|"
            r"out of capacity|"
            r"insufficient host capacity|"
            r"TooManyRequests|"
            r"too many requests|"
            r"rate limit exceeded"
        )

        if not re.search(
            retry_pattern,
            failure_text,
            re.IGNORECASE
        ):
            log("Unrecognized deployment failure.")
            log("Review Oracle Resource Manager logs.")
            sys.exit(1)

        log("Retryable capacity or rate-limit failure.")

    # Submit a new Apply job
    log("Submitting Resource Manager Apply job.")

    details = (
        oci.resource_manager.models.CreateJobDetails(
            stack_id=stack_id,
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

    log("Apply job successfully submitted.")
    log(f"Job status: {response.data.lifecycle_state}")
    log("Oracle will execute the deployment.")
    log("The next scheduled run will check the result.")


if __name__ == "__main__":
    try:
        main()

    except oci.exceptions.ServiceError as error:
        if error.status == 429:
            log("Oracle API rate limit encountered.")
            log("Waiting until next scheduled execution.")
        else:
            log(
                f"OCI error: HTTP {error.status}, "
                f"code={error.code}"
            )
            sys.exit(1)

    except Exception as error:
        log(f"Unexpected error: {type(error).__name__}")
        sys.exit(1)
