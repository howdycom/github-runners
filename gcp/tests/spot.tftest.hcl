mock_provider "google" {}

variables {
  project_id                    = "runner-test"
  github_org                    = "example"
  github_app_id                 = "1"
  github_app_installation_id    = "2"
  github_app_private_key_secret = "github-app-key"
  github_webhook_secret_id      = "github-webhook"
  runner_group                  = "example-runners"
  repositories                  = ["example-repo"]
  source_image                  = "projects/example/global/images/runner"
}

run "spot_disabled_by_default" {
  command = plan

  assert {
    condition     = length(google_cloud_tasks_queue.spot) == 0 && length(google_storage_bucket.spot) == 0
    error_message = "Spot infrastructure must be opt-in."
  }

  assert {
    condition     = local.controller_env.SPOT_ENABLED == "false" && local.controller_env.SPOT_CAPACITY_TIMEOUT_SECONDS == "120"
    error_message = "The default configuration must keep Spot off with a 120-second timeout."
  }
}

run "spot_timeout_and_private_worker" {
  command = plan

  variables {
    spot_enabled                  = true
    spot_capacity_timeout_seconds = 30
  }

  assert {
    condition     = local.controller_env.SPOT_CAPACITY_TIMEOUT_SECONDS == "30"
    error_message = "The controller must receive the configured timeout."
  }

  assert {
    condition     = length(google_cloud_tasks_queue.spot) == 1 && length(google_storage_bucket.spot) == 1
    error_message = "Spot requires its task queue and journal bucket."
  }

  assert {
    condition     = google_cloudfunctions2_function.controller["spot_task"].name == "ghr-spot-task" && endswith(local.controller_env.SPOT_TASK_URL, "/ghr-spot-task")
    error_message = "The queue must target the Spot worker function."
  }

  assert {
    condition     = length(google_cloud_run_v2_service_iam_member.spot_task) == 1 && google_cloud_run_v2_service_iam_member.spot_task[0].role == "roles/run.invoker"
    error_message = "The task invoker must be able to reach the private Spot worker."
  }
}

run "spot_provisioning_paused" {
  command = plan

  variables {
    spot_enabled                  = true
    spot_capacity_timeout_seconds = 0
  }

  assert {
    condition     = length(google_cloud_tasks_queue.spot) == 1 && local.controller_env.SPOT_CAPACITY_TIMEOUT_SECONDS == "0"
    error_message = "Pausing Spot must keep the task queue for reclaim recovery."
  }
}
