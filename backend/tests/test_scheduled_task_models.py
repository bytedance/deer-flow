from deerflow.persistence.models import ScheduledTaskRow, ScheduledTaskRunRow


def test_scheduled_task_models_registered():
    assert ScheduledTaskRow.__tablename__ == "scheduled_tasks"
    assert ScheduledTaskRunRow.__tablename__ == "scheduled_task_runs"
