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

"""Controller-acknowledged media publication and database-loss recovery."""

import copy
from unittest import mock

import sushy

from ironic.common import exception
from ironic.common import states
from ironic.conductor import deployments
from ironic.conductor import steps as conductor_steps
from ironic.conductor import task_manager
from ironic.conductor import utils as manager_utils
from ironic.drivers.modules import boot_mode_utils
from ironic.drivers.modules import image_utils
from ironic.drivers.modules import ramdisk_media
from ironic.drivers.modules.redfish import boot
from ironic.drivers.modules.redfish import power
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.db import utils as db_utils
from ironic.tests.unit.objects import utils as obj_utils

MEDIA_ID = 'dfc1dc07-cd2f-41fe-b41c-46cf5e74bf38'
BOOT_SOURCE = 'https://example.com/attempt/boot.iso'
CONFIG_SOURCE = 'https://example.com/attempt/config.iso'
BOOT_MEDIA = 'https://publisher.example.com/redfish/boot.iso'
CONFIG_MEDIA = 'https://publisher.example.com/redfish/config.iso'


class DurableMediaTestCase(db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.config(use_swift=False, group='redfish')
        self.config(enabled_hardware_types=['redfish'],
                    enabled_deploy_interfaces=['ramdisk'],
                    enabled_power_interfaces=['redfish'],
                    enabled_boot_interfaces=['redfish-virtual-media'],
                    enabled_management_interfaces=['redfish'],
                    enabled_inspect_interfaces=['redfish'],
                    enabled_bios_interfaces=['redfish'])
        self.info = {
            ramdisk_media.VERSION: 1, 'ramdisk_media_id': MEDIA_ID,
            'ramdisk_configuration_required': True,
            'boot_iso': BOOT_SOURCE, 'configdrive': CONFIG_SOURCE,
            'capabilities': {'boot_option': 'ramdisk'},
        }
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', deploy_interface='ramdisk',
            driver_info=db_utils.get_test_redfish_info(),
            instance_info=self.info, provision_state=states.DEPLOYING,
            automated_clean=False)
        self.identity = ramdisk_media.publication_identity(
            self.node, BOOT_MEDIA, CONFIG_MEDIA)

    def acknowledge(self, task):
        task.node.set_instance_info(ramdisk_media.IDENTITY, self.identity)
        task.node.save()

    def devices(self, mock_devices):
        own_boot = mock.Mock(inserted=True, image=BOOT_MEDIA)
        own_config = mock.Mock(inserted=True, image=CONFIG_MEDIA)
        unrelated = mock.Mock(inserted=True, image='https://other/foreign.iso')
        for device in (own_boot, own_config):
            device.eject_media.side_effect = lambda d=device: setattr(
                d, 'inserted', False)
        mock_devices.return_value = [own_boot, own_config, unrelated]
        return own_boot, own_config, unrelated

    def lose_database_record(self, cleanup=False, acknowledged=True):
        # This is the original controller-owned identity, not a copy recovered
        # from the replacement Ironic database or from occupied BMC slots.
        durable_identity = copy.deepcopy(self.identity)
        node_uuid = self.node.uuid
        self.node.destroy()
        info = dict(self.info)
        if acknowledged:
            info[ramdisk_media.IDENTITY] = durable_identity
        info['ramdisk_media_cleanup'] = cleanup
        self.node = obj_utils.create_test_node(
            self.context, uuid=node_uuid, driver='redfish',
            deploy_interface='ramdisk', provision_state=states.ADOPTING,
            driver_info=db_utils.get_test_redfish_info(), instance_info=info,
            driver_internal_info={}, automated_clean=False)

    @mock.patch.object(boot_mode_utils, 'configure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(boot_mode_utils, 'sync_boot_mode', autospec=True)
    @mock.patch.object(boot.RedfishVirtualMediaBoot, '_set_boot_device',
                       autospec=True)
    @mock.patch.object(boot, '_wait_for_durable_media', autospec=True)
    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_inspection_iso_does_not_consume_a_preparation_slot(
            self, mock_system, mock_boot, mock_config, mock_devices,
            mock_insert, mock_publisher, mock_wait, mock_set_boot,
            mock_sync, mock_secure):
        agent_url = ('https://publisher.example.com/redfish/boot-%s.iso'
                     % self.node.uuid)
        agent = mock.Mock(inserted=True, image=agent_url)
        empty = mock.Mock(inserted=False, image=None)
        slots = [agent, empty]
        agent.eject_media.side_effect = lambda: setattr(
            agent, 'inserted', False)
        mock_devices.return_value = slots
        mock_system.return_value.power_state = sushy.SYSTEM_POWER_STATE_OFF
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = CONFIG_MEDIA

        def insert(task, managers, image, media_type, **kwargs):
            for slot in slots:
                if slot.inserted is False:
                    slot.image = image
                    slot.inserted = True
                    return
            raise exception.InstanceDeployFailure('No free media slot')

        mock_insert.side_effect = insert
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.acknowledge(task)
            task.node.set_driver_internal_info('redfish_agent_iso', agent_url)
            task.node.save()
            task.driver.boot.prepare_instance(task)
            task.node.refresh()
            self.assertNotIn('redfish_agent_iso',
                             task.node.driver_internal_info)
        self.assertEqual({BOOT_MEDIA, CONFIG_MEDIA},
                         {slot.image for slot in slots if slot.inserted})
        agent.eject_media.assert_called_once_with()
        empty.eject_media.assert_not_called()
        mock_publisher.return_value.unpublish_image.assert_called_once_with(
            'boot-%s.iso' % self.node.uuid)

    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_retire_agent_media_preserves_unrelated_media(
            self, mock_devices, mock_publisher):
        agent_url = ('https://publisher.example.com/boot-%s.iso'
                     % self.node.uuid)
        agent = mock.Mock(inserted=True, image=agent_url)
        foreign = mock.Mock(inserted=True, image='https://other/foreign.iso')
        agent.eject_media.side_effect = lambda: setattr(
            agent, 'inserted', False)
        mock_devices.return_value = [agent, foreign]
        system = mock.Mock(power_state=sushy.SYSTEM_POWER_STATE_OFF)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info('redfish_agent_iso', agent_url)
            task.node.save()
            task.driver.boot._retire_agent_media(task, system)
        agent.eject_media.assert_called_once_with()
        foreign.eject_media.assert_not_called()

    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_retire_agent_media_requires_its_exact_record(
            self, mock_devices, mock_publisher):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            system = mock.Mock(power_state=sushy.SYSTEM_POWER_STATE_OFF)
            task.driver.boot._retire_agent_media(task, system)
            for value in ('', 'https://other/boot-someone-else.iso',
                          'not-a-url', {'url': 'invalid'}):
                task.node.set_driver_internal_info('redfish_agent_iso', value)
                self.assertRaises(
                    exception.InstanceDeployFailure,
                    task.driver.boot._retire_agent_media, task, system)
        mock_devices.assert_not_called()
        mock_publisher.assert_not_called()

    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_retire_agent_media_requires_power_off(
            self, mock_devices, mock_publisher):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info(
                'redfish_agent_iso',
                'https://publisher.example.com/boot-%s.iso' % self.node.uuid)
            self.assertRaises(
                exception.InstanceDeployFailure,
                task.driver.boot._retire_agent_media, task,
                mock.Mock(power_state=sushy.SYSTEM_POWER_STATE_ON))
        mock_devices.assert_not_called()
        mock_publisher.assert_not_called()

    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_retire_agent_media_releases_optional_agent_configuration(
            self, mock_devices, mock_publisher):
        urls = ['https://publisher.example.com/boot-%s.iso' % self.node.uuid,
                'https://publisher.example.com/image-%s.img' % self.node.uuid]
        devices = [mock.Mock(inserted=True, image=url) for url in urls]
        for device in devices:
            device.eject_media.side_effect = lambda d=device: setattr(
                d, 'inserted', False)
        mock_devices.return_value = devices
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info('redfish_agent_iso', urls[0])
            task.node.set_driver_internal_info('redfish_agent_config', urls[1])
            task.node.save()
            task.driver.boot._retire_agent_media(
                task, mock.Mock(power_state=sushy.SYSTEM_POWER_STATE_OFF))
            task.node.refresh()
            self.assertNotIn('redfish_agent_iso',
                             task.node.driver_internal_info)
            self.assertNotIn('redfish_agent_config',
                             task.node.driver_internal_info)
        for device in devices:
            device.eject_media.assert_called_once_with()
        mock_publisher.return_value.unpublish_image.assert_has_calls([
            mock.call('boot-%s.iso' % self.node.uuid),
            mock.call('image-%s.img' % self.node.uuid)])

    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_cancel_before_acknowledgement_releases_recorded_agent_media(
            self, mock_system, mock_devices, mock_publisher,
            mock_cleanup_config, mock_cleanup_boot):
        agent_url = ('https://publisher.example.com/boot-%s.iso'
                     % self.node.uuid)
        agent = mock.Mock(inserted=True, image=agent_url)
        agent.eject_media.side_effect = lambda: setattr(
            agent, 'inserted', False)
        mock_devices.return_value = [agent]
        mock_system.return_value.power_state = sushy.SYSTEM_POWER_STATE_OFF
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info('redfish_agent_iso', agent_url)
            task.node.save()
            task.driver.boot._eject_all(task)
            task.node.refresh()
            self.assertNotIn('redfish_agent_iso',
                             task.node.driver_internal_info)
        agent.eject_media.assert_called_once_with()

    @mock.patch.object(image_utils, 'ImageHandler', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_unknown_inserted_media_blocks_agent_retirement(
            self, mock_devices, mock_publisher):
        agent_url = ('https://publisher.example.com/boot-%s.iso'
                     % self.node.uuid)
        agent = mock.Mock(inserted=True, image=agent_url)
        unknown = mock.Mock(inserted=True, image=None)
        mock_devices.return_value = [agent, unknown]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info('redfish_agent_iso', agent_url)
            task.node.save()
            self.assertRaises(
                exception.InstanceDeployFailure,
                task.driver.boot._retire_agent_media, task,
                mock.Mock(power_state=sushy.SYSTEM_POWER_STATE_OFF))
            self.assertEqual(agent_url,
                             task.node.driver_internal_info[
                                 'redfish_agent_iso'])
        agent.eject_media.assert_not_called()
        mock_publisher.assert_not_called()

    def test_publish_hold_boot_order_is_opt_in(self):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            steps = task.driver.deploy.get_deploy_steps(task)
            enabled = sorted((s for s in steps if s['priority'] > 0),
                             key=lambda s: s['priority'], reverse=True)
            self.assertEqual(['publish_media', 'hold', 'deploy'],
                             [step['step'] for step in enabled])
            task.node.instance_info.pop(ramdisk_media.VERSION)
            legacy = task.driver.deploy.get_deploy_steps(task)
            self.assertEqual(['deploy'], [step['step'] for step in legacy])

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    def test_publication_does_not_insert_or_power_on(
            self, mock_boot, mock_config, mock_insert, mock_power):
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = CONFIG_MEDIA
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.deploy.publish_media(task)
            record = task.node.driver_internal_info[ramdisk_media.RECORD]
            self.assertEqual(self.identity, record['identity'])
            self.assertFalse(record['acknowledged'])
            self.assertNotIn(ramdisk_media.IDENTITY, task.node.instance_info)
        mock_insert.assert_not_called()
        mock_power.assert_not_called()
        self.assertTrue(mock_boot.call_args.kwargs['atomic'])
        self.assertTrue(mock_config.call_args.kwargs['atomic'])

    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    def test_unacknowledged_plan_cannot_insert_media(
            self, mock_insert, mock_system):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaisesRegex(
                exception.InstanceDeployFailure, 'ownership is missing',
                task.driver.boot.prepare_instance, task)
        mock_system.assert_not_called()
        mock_insert.assert_not_called()

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(boot.RedfishVirtualMediaBoot, '_set_boot_device',
                       autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_database_and_publication_loss_preserves_running_guest(
            self, mock_system, mock_boot, mock_config, mock_devices,
            mock_eject, mock_insert, mock_set_boot, mock_power):
        self.lose_database_record()
        mock_system.return_value.power_state = sushy.SYSTEM_POWER_STATE_ON
        self.devices(mock_devices)
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = CONFIG_MEDIA
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertEqual({}, task.node.driver_internal_info)
            task.driver.deploy.prepare(task)
            record = task.node.driver_internal_info[ramdisk_media.RECORD]
            self.assertEqual(self.identity, record['identity'])
            self.assertTrue(record['acknowledged'])
            self.assertEqual(BOOT_MEDIA, record['boot'])
            self.assertEqual(CONFIG_MEDIA, record['configdrive'])
        mock_boot.assert_called_once()
        mock_config.assert_called_once()
        mock_eject.assert_not_called()
        mock_insert.assert_not_called()
        mock_set_boot.assert_not_called()
        mock_power.assert_not_called()

    @mock.patch.object(boot, '_wait_for_durable_media', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(boot.RedfishVirtualMediaBoot,
                       'publish_deployment_media', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_running_guest_with_missing_media_fails_without_replacement(
            self, mock_system, mock_publish, mock_insert, mock_wait):
        self.lose_database_record()
        mock_system.return_value.power_state = sushy.SYSTEM_POWER_STATE_ON
        mock_wait.side_effect = exception.InstanceDeployFailure(
            'Missing media')
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaises(exception.InstanceDeployFailure,
                              task.driver.deploy.prepare, task)
        mock_publish.assert_not_called()
        mock_insert.assert_not_called()

    @mock.patch.object(boot_mode_utils, 'configure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(boot_mode_utils, 'sync_boot_mode', autospec=True)
    @mock.patch.object(boot.RedfishVirtualMediaBoot, '_set_boot_device',
                       autospec=True)
    @mock.patch.object(boot, '_wait_for_durable_media', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_offline_adoption_repairs_partial_insertion_without_power_on(
            self, mock_system, mock_boot, mock_config, mock_insert,
            mock_wait, mock_set_boot, mock_sync, mock_secure):
        self.lose_database_record()
        mock_system.return_value.power_state = sushy.SYSTEM_POWER_STATE_OFF
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = CONFIG_MEDIA
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.deploy.prepare(task)
        self.assertEqual(2, mock_insert.call_count)
        for call in mock_insert.call_args_list:
            self.assertTrue(call.kwargs['preserve_existing'])
        mock_wait.assert_called_once()
        mock_set_boot.assert_called_once()

    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_republished_identity_cannot_change_after_acknowledgement(
            self, mock_system, mock_boot, mock_config):
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = 'https://other/config.iso'
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.acknowledge(task)
            self.assertRaisesRegex(
                exception.InstanceDeployFailure, 'does not match',
                task.driver.boot.publish_deployment_media, task)

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_cleanup_recovers_without_sources_and_preserves_unrelated_media(
            self, mock_system, mock_devices, mock_eject, mock_fetch_config,
            mock_fetch_boot, mock_cleanup_boot, mock_cleanup_config,
            mock_secure):
        self.lose_database_record(cleanup=True)
        own_boot, own_config, foreign = self.devices(mock_devices)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.deploy.prepare(task)
            task.driver.boot.clean_up_instance(task)
            self.assertNotIn(ramdisk_media.RECORD,
                             task.node.driver_internal_info)
        own_boot.eject_media.assert_called_once_with()
        own_config.eject_media.assert_called_once_with()
        foreign.eject_media.assert_not_called()
        mock_eject.assert_not_called()
        mock_fetch_boot.assert_not_called()
        mock_fetch_config.assert_not_called()
        mock_cleanup_boot.assert_called_once()
        mock_cleanup_config.assert_called_once()

    @mock.patch.object(boot, '_deployment_media', autospec=True)
    def test_unknown_slot_blocks_all_ejection(self, mock_devices):
        own, _, _ = self.devices(mock_devices)
        unknown = mock.Mock(inserted=None, image='https://unknown/image.iso')
        mock_devices.return_value = [own, unknown]
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaisesRegex(
                exception.InstanceDeployFailure, 'Cannot identify',
                boot._eject_durable_media, task, [], self.identity)
        own.eject_media.assert_not_called()
        unknown.eject_media.assert_not_called()

    def test_publication_names_bind_node_and_deployment(self):
        self.assertEqual('boot-%s-%s.iso' % (self.node.uuid, MEDIA_ID),
                         image_utils._get_name(self.node, 'boot', '.iso'))
        self.assertEqual('configdrive-%s-%s.iso' % (self.node.uuid, MEDIA_ID),
                         image_utils._get_name(
                             self.node, 'configdrive', '.iso'))
        self.node.instance_info['ramdisk_media_id'] = '../unsafe'
        self.assertRaises(exception.InvalidParameterValue,
                          image_utils._get_name, self.node, 'boot', '.iso')

    def test_identity_rejects_wrong_target_or_source(self):
        for key, value in (('node_uuid', 'other'), ('media_id', 'other'),
                           ('version', True), ('boot_source_sha256', '0' * 64),
                           ('configuration_media_sha256', 'not-a-hash')):
            identity = dict(self.identity)
            identity[key] = value
            self.assertRaises(exception.InstanceDeployFailure,
                              ramdisk_media.validate, self.node, identity)

    def test_unsupported_protocol_cannot_use_legacy_path(self):
        for version in (True, '1', 2, 0):
            self.node.instance_info[ramdisk_media.VERSION] = version
            self.assertRaises(exception.InvalidParameterValue,
                              ramdisk_media.requested, self.node)

    @mock.patch.object(power, '_set_power_state', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_power_on_and_reboot_cannot_bypass_acknowledgement(
            self, mock_system, mock_set_power):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaises(exception.InstanceDeployFailure,
                              task.driver.power.set_power_state,
                              task, states.POWER_ON)
            self.assertRaises(exception.InstanceDeployFailure,
                              task.driver.power.reboot, task)
        mock_set_power.assert_not_called()

    @mock.patch.object(power, '_set_power_state', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_shutdown_remains_possible_when_media_recovery_failed(
            self, mock_system, mock_set_power):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.driver.power.set_power_state(task, states.POWER_OFF)
            mock_set_power.assert_called_once_with(
                task, mock_system.return_value, states.POWER_OFF, timeout=None)

    def test_unsupported_power_interface_fails_before_deployment(self):
        with task_manager.acquire(self.context, self.node.uuid) as task, \
                mock.patch.object(type(task.driver.power), 'capabilities', []):
            self.assertRaisesRegex(
                exception.InvalidParameterValue, 'Power interface',
                task.driver.deploy._validate_configdrive, task)

    @mock.patch.object(manager_utils, 'node_power_action', autospec=True)
    @mock.patch.object(boot, '_insert_vmedia', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    def test_conductor_stops_at_hold_before_any_media_insertion(
            self, mock_boot, mock_config, mock_insert, mock_power):
        mock_boot.return_value = BOOT_MEDIA
        mock_config.return_value = CONFIG_MEDIA
        with task_manager.acquire(self.context, self.node.uuid) as task:
            conductor_steps.set_node_deployment_steps(task)
            deployments.do_next_deploy_step(task, 0)
            self.assertEqual(states.DEPLOYHOLD, task.node.provision_state)
            self.assertEqual('hold', task.node.deploy_step['step'])
            self.assertEqual(self.identity,
                             task.node.driver_internal_info[
                                 ramdisk_media.RECORD]['identity'])
        mock_insert.assert_not_called()
        mock_power.assert_not_called()

    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(boot, '_eject_vmedia', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_repeated_cleanup_keeps_proof_when_request_flags_disappear(
            self, mock_system, mock_devices, mock_legacy_eject,
            mock_cleanup_boot, mock_cleanup_config):
        own_boot, own_config, foreign = self.devices(mock_devices)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.set_driver_internal_info(ramdisk_media.RECORD, {
                'identity': self.identity, 'acknowledged': True})
            task.node.instance_info.pop(ramdisk_media.VERSION)
            task.node.instance_info.pop('ramdisk_configuration_required')
            task.driver.boot._eject_all(task)
            task.driver.boot._eject_all(task)
        own_boot.eject_media.assert_called_once_with()
        own_config.eject_media.assert_called_once_with()
        foreign.eject_media.assert_not_called()
        mock_legacy_eject.assert_not_called()

    def test_automated_cleaning_requires_an_explicit_supported_contract(self):
        with task_manager.acquire(self.context, self.node.uuid) as task:
            task.node.automated_clean = True
            self.assertRaisesRegex(
                exception.InvalidParameterValue, 'automated cleaning',
                task.driver.deploy._validate_configdrive, task)

    @mock.patch.object(boot_mode_utils, 'deconfigure_secure_boot_if_needed',
                       autospec=True)
    @mock.patch.object(image_utils, 'cleanup_disk_image', autospec=True)
    @mock.patch.object(image_utils, 'cleanup_iso_image', autospec=True)
    @mock.patch.object(image_utils, 'prepare_boot_iso', autospec=True)
    @mock.patch.object(image_utils, 'prepare_configdrive_image', autospec=True)
    @mock.patch.object(boot, '_deployment_media', autospec=True)
    @mock.patch.object(redfish_utils, 'get_system', autospec=True)
    def test_database_loss_before_acknowledgement_can_cancel_cleanly(
            self, mock_system, mock_devices, mock_fetch_config,
            mock_fetch_boot, mock_cleanup_boot, mock_cleanup_config,
            mock_secure):
        self.lose_database_record(cleanup=True, acknowledged=False)
        with task_manager.acquire(self.context, self.node.uuid) as task:
            mock_devices.return_value = [mock.Mock(inserted=False)]
            task.driver.deploy.prepare(task)
            task.driver.boot.clean_up_instance(task)
            self.assertNotIn(ramdisk_media.IDENTITY, task.node.instance_info)
            self.assertNotIn(ramdisk_media.RECORD,
                             task.node.driver_internal_info)
        mock_fetch_boot.assert_not_called()
        mock_fetch_config.assert_not_called()
        mock_cleanup_boot.assert_called_once()
        mock_cleanup_config.assert_called_once()

    def test_expiring_publication_backend_is_rejected_before_deploy(self):
        self.config(use_swift=True, group='redfish')
        with task_manager.acquire(self.context, self.node.uuid) as task:
            self.assertRaisesRegex(
                exception.InvalidParameterValue, 'stable local HTTP',
                task.driver.boot.validate, task)

    def test_invalid_source_is_rejected_before_publication(self):
        for field, value in (('configdrive', {'meta_data': {}}),
                             ('boot_iso', ''),
                             ('configdrive', 'ftp://example.com/config.iso')):
            info = dict(self.node.instance_info)
            info[field] = value
            node = mock.Mock(instance_info=info)
            self.assertRaises(exception.InvalidParameterValue,
                              ramdisk_media.validate_sources, node)
