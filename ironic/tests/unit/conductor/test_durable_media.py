# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Agentless deployment resumes from the persisted media acknowledgement."""

from unittest import mock

import oslo_messaging as messaging
from oslo_utils import uuidutils

from ironic.common import exception
from ironic.common import states
from ironic.conductor import deployments
from ironic.conductor import manager
from ironic.drivers.modules import ramdisk
from ironic.drivers.modules import ramdisk_media
from ironic.tests.unit.conductor import mgr_utils
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.objects import utils as obj_utils


@mgr_utils.mock_record_keepalive
class DurableMediaConductorTestCase(mgr_utils.ServiceSetUpMixin,
                                    db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.config(enabled_deploy_interfaces=['ramdisk', 'direct'])
        self.node = obj_utils.create_test_node(
            self.context, driver='fake-hardware', deploy_interface='ramdisk',
            provision_state=states.DEPLOYHOLD,
            target_provision_state=states.ACTIVE,
            deploy_step={'interface': 'deploy', 'step': 'hold'},
            instance_info={ramdisk_media.VERSION: 1,
                           'ramdisk_media_id': uuidutils.generate_uuid(),
                           'boot_iso': 'https://source/boot.iso',
                           'configdrive': 'https://source/config.iso'})
        self.identity = ramdisk_media.publication_identity(
            self.node, 'https://published/boot.iso',
            'https://published/config.iso')
        self.node.set_driver_internal_info(ramdisk_media.RECORD,
                                           {'identity': self.identity})
        self.node.save()
        self._start_service()

    @mock.patch.object(manager.ConductorManager, '_spawn_worker',
                       autospec=True)
    def test_acknowledged_unhold_runs_without_agent_heartbeat(self, spawn):
        self.node.set_instance_info(ramdisk_media.IDENTITY, self.identity)
        self.node.set_driver_internal_info('deploy_steps', [
            {'interface': 'deploy', 'step': 'publish_media', 'priority': 110},
            {'interface': 'deploy', 'step': 'hold', 'priority': 105},
            {'interface': 'deploy', 'step': 'deploy', 'priority': 100}])
        self.node.set_driver_internal_info('deploy_step_index', 1)
        self.node.set_driver_internal_info('steps_validated', True)
        self.node.save()
        self.service.do_provisioning_action(
            self.context, self.node.uuid, 'unhold')
        self.node.refresh()
        self.assertEqual(states.DEPLOYING, self.node.provision_state)
        spawn.assert_called_once_with(
            self.service, deployments.continue_node_deploy, mock.ANY)
        task = spawn.call_args.args[2]
        try:
            with mock.patch.object(ramdisk.RamdiskDeploy, 'deploy',
                                   autospec=True, return_value=None) as deploy:
                deployments.continue_node_deploy(task)
                deploy.assert_called_once()
        finally:
            task.release_resources()
        self.node.refresh()
        self.assertEqual(states.ACTIVE, self.node.provision_state)

    @mock.patch.object(manager.ConductorManager, '_spawn_worker',
                       autospec=True)
    def test_retried_unhold_resumes_interrupted_transition(self, spawn):
        self.node.provision_state = states.DEPLOYWAIT
        self.node.set_instance_info(ramdisk_media.IDENTITY, self.identity)
        self.node.save()
        self.service.do_provisioning_action(
            self.context, self.node.uuid, 'unhold')
        self.node.refresh()
        self.assertEqual(states.DEPLOYING, self.node.provision_state)
        spawn.assert_called_once_with(
            self.service, deployments.continue_node_deploy, mock.ANY)

    @mock.patch.object(manager.ConductorManager, '_spawn_worker',
                       autospec=True)
    def test_missing_acknowledgement_or_cleanup_never_resumes(self, spawn):
        for cleanup in (False, True):
            if cleanup:
                self.node.set_instance_info(ramdisk_media.IDENTITY,
                                            self.identity)
                self.node.set_instance_info('ramdisk_media_cleanup', True)
                self.node.save()
            error = self.assertRaises(
                messaging.rpc.ExpectedException,
                self.service.do_provisioning_action,
                self.context, self.node.uuid, 'unhold')
            self.assertEqual(exception.InvalidParameterValue,
                             error.exc_info[0])
            self.node.refresh()
            self.assertEqual(states.DEPLOYHOLD, self.node.provision_state)
        spawn.assert_not_called()

    @mock.patch.object(manager.ConductorManager, '_spawn_worker',
                       autospec=True)
    def test_cancellation_uses_teardown_without_resuming_deploy(self, spawn):
        self.node.set_instance_info('ramdisk_media_cleanup', True)
        self.node.save()
        self.service.do_provisioning_action(
            self.context, self.node.uuid, 'abort')
        spawn.assert_called_once_with(
            self.service, self.service._do_node_tear_down,
            mock.ANY, states.DEPLOYHOLD)

    @mock.patch.object(manager.ConductorManager, '_spawn_worker',
                       autospec=True)
    def test_failed_worker_spawn_can_be_retried(self, spawn):
        self.node.set_instance_info(ramdisk_media.IDENTITY, self.identity)
        self.node.save()
        spawn.side_effect = exception.NoFreeConductorWorker()
        error = self.assertRaises(
            messaging.rpc.ExpectedException,
            self.service.do_provisioning_action,
            self.context, self.node.uuid, 'unhold')
        self.assertEqual(exception.NoFreeConductorWorker, error.exc_info[0])
        self.node.refresh()
        self.assertEqual(states.DEPLOYWAIT, self.node.provision_state)
        spawn.side_effect = None
        self.service.do_provisioning_action(
            self.context, self.node.uuid, 'unhold')
        self.node.refresh()
        self.assertEqual(states.DEPLOYING, self.node.provision_state)
