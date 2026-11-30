resource "google_service_account" "spot_task" {
  count = var.spot_enabled ? 1 : 0

  account_id   = "${var.name_prefix}-spot-task"
  display_name = "GitHub runner Spot task invoker"

  depends_on = [google_project_service.required]
}

data "google_project" "spot" {
  count = var.spot_enabled ? 1 : 0

  project_id = var.project_id
}

resource "google_cloud_tasks_queue" "spot" {
  count = var.spot_enabled ? 1 : 0

  name     = "${var.name_prefix}-spot"
  location = var.region

  retry_config {
    max_attempts       = -1
    max_retry_duration = "3600s"
    min_backoff        = "5s"
    max_backoff        = "30s"
  }

  depends_on = [google_project_service.required]
}

resource "google_cloud_tasks_queue_iam_member" "spot_enqueue" {
  count = var.spot_enabled ? 1 : 0

  location = var.region
  name     = google_cloud_tasks_queue.spot[0].name
  role     = "roles/cloudtasks.enqueuer"
  member   = google_service_account.controller.member
}

resource "google_service_account_iam_member" "spot_task_act_as" {
  count = var.spot_enabled ? 1 : 0

  service_account_id = google_service_account.spot_task[0].name
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.controller.member
}

resource "google_service_account_iam_member" "spot_task_agent" {
  count = var.spot_enabled ? 1 : 0

  service_account_id = google_service_account.spot_task[0].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:service-${data.google_project.spot[0].number}@gcp-sa-cloudtasks.iam.gserviceaccount.com"

  depends_on = [google_cloud_tasks_queue.spot]
}

resource "google_cloud_run_v2_service_iam_member" "spot_task" {
  count = var.spot_enabled ? 1 : 0

  name     = google_cloudfunctions2_function.controller["spot_task"].service_config[0].service
  location = var.region
  role     = "roles/run.invoker"
  member   = google_service_account.spot_task[0].member
}

resource "google_storage_bucket" "spot" {
  count = var.spot_enabled ? 1 : 0

  name                        = "${var.project_id}-${var.name_prefix}-spot"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true

  lifecycle_rule {
    condition {
      age = 7
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "spot_journal" {
  for_each = var.spot_enabled ? toset(["roles/storage.objectCreator", "roles/storage.objectViewer"]) : toset([])

  bucket = google_storage_bucket.spot[0].name
  role   = each.value
  member = google_service_account.controller.member
}
