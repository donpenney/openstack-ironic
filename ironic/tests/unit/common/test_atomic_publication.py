#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Atomic publication preserves readers and prior files on failure."""

from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import mock

from ironic.common import image_publisher
from ironic.common import utils
from ironic.drivers.modules import image_utils
from ironic.tests.unit.db import base as db_base
from ironic.tests.unit.objects import utils as obj_utils


class AtomicPublicationTestCase(db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.config(use_swift=False, group='redfish')
        self.node = obj_utils.create_test_node(
            self.context, driver='redfish', instance_info={
                'ramdisk_media_ownership_version': 1,
                'ramdisk_media_id': 'dfc1dc07-cd2f-41fe-b41c-46cf5e74bf38'})
        self.task = SimpleNamespace(node=self.node, context=self.context)

    def publish(self, directory, source):
        self.config(http_root=str(directory),
                    http_url='http://images.example.com', group='deploy')
        image_utils.prepare_disk_image(
            self.task, str(source), prefix='configdrive', suffix='.iso',
            atomic=True)
        return (directory / 'redfish' / image_utils._get_name(
            self.node, prefix='configdrive', suffix='.iso'))

    @mock.patch.object(utils, 'execute', autospec=True)
    def test_republication_preserves_open_reader(self, mock_execute):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            old = directory / 'old.iso'
            new = directory / 'new.iso'
            old.write_bytes(b'original ISO contents')
            new.write_bytes(b'new ISO contents')
            published = self.publish(directory, old)
            with published.open('rb') as reader:
                self.publish(directory, new)
                self.assertEqual(b'original ISO contents', reader.read())
            self.assertEqual(b'original ISO contents', old.read_bytes())
            self.assertEqual(b'new ISO contents', published.read_bytes())

    @mock.patch.object(utils, 'execute', autospec=True)
    def test_failed_copy_keeps_the_existing_publication(self, mock_execute):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            old = directory / 'old.iso'
            new = directory / 'new.iso'
            old.write_bytes(b'original ISO contents')
            new.write_bytes(b'new ISO contents')
            published = self.publish(directory, old)

            def partial_copy(source, destination):
                Path(destination).write_bytes(b'partial copy')
                raise OSError('interrupted copy')

            with mock.patch.object(image_publisher.os, 'link', autospec=True,
                                   side_effect=OSError('cross-device link')), \
                    mock.patch.object(image_publisher.shutil, 'copyfile',
                                      autospec=True, side_effect=partial_copy):
                self.assertRaises(OSError, self.publish, directory, new)
            self.assertEqual(b'original ISO contents', published.read_bytes())
            entries = [entry.name for entry in published.parent.iterdir()]
            self.assertEqual([published.name], entries)

    @mock.patch.object(utils, 'execute', autospec=True)
    def test_cleanup_removes_only_own_abandoned_staging(self, mock_execute):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / 'source.iso'
            source.write_bytes(b'ISO contents')
            published = self.publish(directory, source)
            staging_name = '.' + published.name + '.abandoned'
            abandoned = published.parent / staging_name
            abandoned.mkdir()
            (abandoned / published.name).write_bytes(b'partial copy')
            other = published.parent / '.other-deployment.iso.abandoned'
            other.mkdir()
            image_utils.ImageHandler.unpublish_image_for_node(
                self.node, prefix='configdrive', suffix='.iso')
            self.assertFalse(published.exists())
            self.assertFalse(abandoned.exists())
            self.assertTrue(other.exists())
