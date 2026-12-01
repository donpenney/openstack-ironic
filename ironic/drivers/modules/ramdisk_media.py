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

"""Durable ownership for concurrent ramdisk boot and configuration media."""

import hashlib
import re
from urllib import parse as urlparse

from oslo_utils import uuidutils

from ironic.common import exception
from ironic.common.i18n import _
from ironic.common import states

VERSION = 'ramdisk_media_ownership_version'
IDENTITY = 'ramdisk_media_identity'
RECORD = 'ramdisk_virtual_media'
HASH_KEYS = ('boot_source_sha256', 'configuration_source_sha256',
             'boot_media_sha256', 'configuration_media_sha256')


def fingerprint(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def requested(node):
    version = node.instance_info.get(VERSION)
    recorded = node.driver_internal_info.get(RECORD, {}).get('identity')
    if version is None:
        return bool(recorded or node.instance_info.get(IDENTITY))
    if type(version) is not int or version != 1:
        raise exception.InvalidParameterValue(
            _('Unsupported ramdisk media ownership protocol'))
    return True


def media_id(node):
    value = node.instance_info.get('ramdisk_media_id')
    if not isinstance(value, str) or not uuidutils.is_uuid_like(value):
        raise exception.InvalidParameterValue(
            _('A UUID ramdisk_media_id is required for durable media'))
    return value


def validate_sources(node, configuration=True):
    fields = ('boot_iso', 'configdrive') if configuration else ('boot_iso',)
    for field in fields:
        value = node.instance_info.get(field)
        try:
            parsed = (urlparse.urlsplit(value)
                      if isinstance(value, str) else None)
            valid = (parsed and parsed.scheme.lower() in ('http', 'https')
                     and parsed.hostname)
        except ValueError:
            valid = False
        if not valid:
            raise exception.InvalidParameterValue(
                _('Durable ramdisk media requires an HTTP(S) URL for %s')
                % field)


def publication_identity(node, boot_url, configuration_url):
    return {
        'version': 1, 'node_uuid': node.uuid, 'media_id': media_id(node),
        'boot_source_sha256': fingerprint(node.instance_info['boot_iso']),
        'configuration_source_sha256': fingerprint(
            node.instance_info['configdrive']),
        'boot_media_sha256': fingerprint(boot_url),
        'configuration_media_sha256': fingerprint(configuration_url),
    }


def validate(node, identity):
    if not isinstance(identity, dict):
        raise exception.InstanceDeployFailure(
            _('Durable ramdisk media ownership is missing'))
    if (type(identity.get('version')) is not int
            or identity['version'] != 1
            or identity.get('node_uuid') != node.uuid
            or identity.get('media_id') != media_id(node)):
        raise exception.InstanceDeployFailure(
            _('Durable ramdisk media belongs to another node or deployment'))
    for key in HASH_KEYS:
        value = identity.get(key)
        if (not isinstance(value, str)
                or not re.fullmatch('[0-9a-f]{64}', value)):
            raise exception.InstanceDeployFailure(
                _('Invalid durable ramdisk media fingerprint'))
    if (identity['boot_media_sha256']
            == identity['configuration_media_sha256']):
        raise exception.InstanceDeployFailure(
            _('Boot and configuration media identities must differ'))
    for field, key in (('boot_iso', 'boot_source_sha256'),
                       ('configdrive', 'configuration_source_sha256')):
        source = node.instance_info.get(field)
        if (not isinstance(source, str) or not source
                or fingerprint(source) != identity[key]):
            raise exception.InstanceDeployFailure(
                _('Durable ramdisk media source identity changed'))
    return identity


def acknowledged(node, required=True):
    identity = node.instance_info.get(IDENTITY)
    recorded = node.driver_internal_info.get(RECORD, {}).get('identity')
    if identity is None and recorded is not None:
        # A publication plan is not an acknowledgement. It is usable only
        # after the controller returned the same durable identity once.
        record = node.driver_internal_info[RECORD]
        if record.get('acknowledged'):
            identity = recorded
    if identity is None and not required:
        return None
    identity = validate(node, identity)
    if recorded is not None and recorded != identity:
        raise exception.InstanceDeployFailure(
            _('Durable ramdisk publication plan changed'))
    return identity


def publication_hold(node):
    """Identify the controller barrier, including interrupted unhold."""
    step = node.deploy_step or {}
    return (node.provision_state in (states.DEPLOYHOLD, states.DEPLOYWAIT)
            and node.deploy_interface == 'ramdisk'
            and step.get('interface') == 'deploy'
            and step.get('step') == 'hold'
            and type(node.instance_info.get(VERSION)) is int
            and node.instance_info[VERSION] == 1)


def allows_held_update(node, patch):
    """Permit only acknowledgement or teardown intent at this hold."""
    if not publication_hold(node) or not patch:
        return False
    planned = node.driver_internal_info.get(RECORD, {}).get('identity')
    if not isinstance(planned, dict):
        return False
    for operation in patch:
        if operation['op'] not in ('add', 'replace'):
            return False
        if operation['path'] == '/instance_info/ramdisk_media_cleanup':
            if operation.get('value') is not True:
                return False
        elif operation['path'] == '/instance_info/' + IDENTITY:
            value = operation.get('value')
            try:
                validate(node, value)
            except exception.IronicException:
                return False
            if (value != planned
                    or node.instance_info.get(IDENTITY, value) != value):
                return False
        else:
            return False
    return True
