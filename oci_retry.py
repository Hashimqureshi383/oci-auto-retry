import os
import sys
import re
import uuid
import oci

from datetime import datetime, timezone

# ==========================================
# OCI Auto Retry V3
# ==========================================

config = {
    "user": os.environ["OCI_USER"],
    "tenancy": os.environ["OCI_TENANCY"],
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "region": os.environ["OCI_REGION"],
    "key_content": os.environ["OCI_PRIVATE_KEY"]
}

STACK_ID = os.environ["OCI_STACK_ID"]
MAX_APPLY_ATTEMPTS = 1000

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


def normalize(text):

    text = re.sub(
        r"\x1b\[[0-?]*[ -/]*[@-~]",
        "",
        text
    )

    text = text.replace("│", " ")
    text = text.replace("╷", " ")
    text = text.replace("╵", " ")
    text = re.sub(r"\s+", " ", text)

    return text.strip().lower()


def read_response_data(data):

    if data is None:
        return ""

    if isinstance(data, str):
        return data

    if isinstance(data, bytes):
        return data.decode(
            "utf-8", errors="replace"
        )

    if hasattr(data, "content"):
        return read_response_data(data.content)

    return ""


def get_failure_information(job_id):

    messages = []

    # Method 1: Job failure metadata
    try:

        job = client.get_job(job_id).data

        details = getattr(
            job, "failure_details", None
        )

        if details:

            code = getattr(details, "code", "") or ""
            message = getattr(
                details, "message", ""
            ) or ""

            messages.append(str(code))
            messages.append(str(message))

            log(f"Job failure code: {code}")
            log("Retrieved job failure metadata.")

        else:
            log("No job failure metadata available.")

    except Exception as error:

        log(
            "Failure metadata retrieval failed: "
            + type(error).__name__
        )

    # Method 2: Standard console logs
    try:

        response = (
            oci.pagination.list_call_get_all_results(
                client.get_job_logs,
                job_id
            )
        )

        entries = response.data or []

        for entry in entries:

            message = getattr(
                entry, "message", None
            )

            if message:
                messages.append(str(message))

        log(f"Retrieved {len(entries)} log entries.")

    except Exception as error:

        log(
            "Console log retrieval failed: "
            + type(error).__name__
        )

    # Method 3: Raw console logs
    try:

        response = client.get_job_logs_content(
            job_id
        )

        raw_text = read_response_data(
            response.data
        )

        if raw_text:
            messages.append(raw_text)

        log(f"Raw logs: {len(raw_text)} characters.")

    except Exception as error:

        log(
            "Raw log retrieval failed: "
            + type(error).__name__
        )

    # Method 4: Detailed Terraform logs
    try:

        response = (
            client.get_job_detailed_log_content(
                job_id
            )
        )

        detailed_text = read_response_data(
            response.data
        )

        if detailed_text:
            messages.append(detailed_text)

        log(
            f"Detailed logs: "
            f"{len(detailed_text)} characters."
        )

    except Exception as error:

        log(
            "Detailed log retrieval unavailable: "
            + type(error).__name__
        )

    return normalize("\n".join(messages))

def send_success_email():
    topic_id = os.environ["OCI_TOPIC_ID"]

    control_client = oci.ons.NotificationControlPlaneClient(
        config
    )

    topic = control_client.get_topic(topic_id).data

    notification_client = oci.ons.NotificationDataPlaneClient(
        config,
        service_endpoint=topic.api_endpoint
    )

    notification_client.publish_message(
        topic_id=topic_id,
        message_details=oci.ons.models.MessageDetails(
            title="SUCCESS: Oracle Cloud Instance Deployment",
            body=(
                "Your Oracle Resource Manager Apply job "
                "has succeeded in Singapore.\n\n"
                "Please verify the instance is RUNNING "
                "in your OCI Console.\n\n"
                "https://cloud.oracle.com/"
            )
        )
    )

    log("Success email notification submitted.")
    
def main():

    log("Starting OCI deployment check - V3.")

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

        log("Existing job is active.")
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

    # Stop after successful deployment
    if any(
        job.lifecycle_state == "SUCCEEDED"
        for job in apply_jobs
    ):
        log("SUCCESS: Stack already deployed.")
    
        send_success_email()
    
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("deployment_succeeded=true\n")
    
        return

    # Safety limit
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

        failure_text = get_failure_information(
            latest.id
        )

        log(
            f"Combined failure information: "
            f"{len(failure_text)} characters."
        )

        # Permanent errors
        blocking_pattern = (
            r"limitexceeded|quotaexceeded|"
            r"quota exceeded|service limit exceeded|"
            r"notauthorized|notauthenticated|"
            r"invalidparameter|authentication failed|"
            r"authorization failed"
        )

        if re.search(
            blocking_pattern, failure_text
        ):

            log("Non-retryable error detected.")
            log("Manual correction required.")
            sys.exit(1)

        # Capacity errors
        capacity_pattern = (
            r"out of (host )?capacity|"
            r"outofhostcapacity|outofcapacity|"
            r"insufficient (host )?capacity|"
            r"not enough (host )?capacity|"
            r"capacity is (currently )?unavailable|"
            r"no (available )?host capacity|"
            r"no capacity available|"
            r"unable to find available capacity|"
            r"host capacity (is )?unavailable"
        )

        # Rate-limit errors
        rate_pattern = (
            r"toomanyrequests|"
            r"too many requests|"
            r"rate limit exceeded"
        )

        if re.search(capacity_pattern, failure_text):

            log("Confirmed capacity error.")
            log("Retrying deployment.")

        elif re.search(rate_pattern, failure_text):

            log("Confirmed rate-limit error.")
            log("Retrying deployment.")

        else:

            log("Failure reason could not be confirmed.")
            log("No new Apply job submitted.")
            log("Inspect OCI or run a manual diagnostic.")
            sys.exit(1)

    # Submit new deployment
    log("Submitting Resource Manager Apply job.")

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

    log("New Apply job successfully submitted.")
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
                f"OCI API error: HTTP {error.status}, "
                f"code={error.code}"
            )
            sys.exit(1)

    except Exception as error:

        log(
            f"Unexpected error: "
            f"{type(error).__name__}"
        )
        sys.exit(1)
