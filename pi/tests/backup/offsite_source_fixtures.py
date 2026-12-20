"""Source controls exercised via the same CLI entry used by the shell launcher."""
import json
from unittest.mock import patch

import offsite_control
from offsite_schedule_state import SOURCE_INTENT
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase


class SourceCase(ScheduledCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(offsite_control, 'time', self.clock))
        self.enterContext(patch('offsite_availability.remote_availability', return_value=None))
        self.intent = self.cfg.state / SOURCE_INTENT
        offsite_control.save_control(self.cfg, self.control(), sources=['exfat512'])

    def source_status(self):
        return json.loads(self.cli('dashboard'))['source_controls']

    def edit(self, source, action, *extra, expected=0, view=None, label=None):
        view = self.source_status() if view is None else view
        return self.cli('source-control', '--remote', '--label', label or view['label'],
                        '--revision', view['control_revision'], '--source-revision', view['revision'],
                        '--source', source, '--action', action, *extra, expected=expected)
