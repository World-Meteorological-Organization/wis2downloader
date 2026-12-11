import logging

import pytest
from celery.app.trace import LOG_FAILURE, LOG_RECEIVED, LOG_RETRY, LOG_SUCCESS

from task_manager.worker import DropRoutineLines

DOWNLOAD = 'task_manager.tasks.wis2.download_from_wis2'
OTHER = 'task_manager.tasks.scheduled_tasks.clean_directory'


def _record(msg, name):
    args = {'id': 'abc', 'name': name, 'return_value': "{'id': 'x'}", 'runtime': 0.1,
            'exc': 'boom', 'description': 'raised unexpected'}
    return logging.LogRecord('celery', logging.INFO, __file__, 1, msg, (args,), None)


@pytest.mark.parametrize('msg', [LOG_RECEIVED, LOG_SUCCESS, LOG_RETRY])
def test_download_task_routine_lines_dropped(msg):
    assert not DropRoutineLines().filter(_record(msg, DOWNLOAD))


@pytest.mark.parametrize('msg', [LOG_RECEIVED, LOG_SUCCESS, LOG_RETRY])
def test_other_task_kept(msg):
    assert DropRoutineLines().filter(_record(msg, OTHER))


def test_download_task_failure_kept():
    assert DropRoutineLines().filter(_record(LOG_FAILURE, DOWNLOAD))


def test_non_mapping_args_kept():
    record = logging.LogRecord('celery', logging.INFO, __file__, 1, "x %s", ('y',), None)

    assert DropRoutineLines().filter(record)
    assert record.getMessage() == "x y"
