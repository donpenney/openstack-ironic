# Copyright 2019 Red Hat, Inc.
# All Rights Reserved.
#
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

import hashlib
from urllib import parse as urlparse

from oslo_log import log
import sushy
import tenacity

from ironic.common import boot_devices
from ironic.common import exception
from ironic.common.i18n import _
from ironic.common import image_publisher
from ironic.common import states
from ironic.common import utils as common_utils
from ironic.conductor import configdrive_utils
from ironic.conductor import utils as manager_utils
from ironic.conf import CONF
from ironic.drivers import base
from ironic.drivers.modules import boot_mode_utils
from ironic.drivers.modules import deploy_utils
from ironic.drivers.modules import image_utils
from ironic.drivers.modules import ramdisk_media
from ironic.drivers.modules.redfish import utils as redfish_utils
from ironic.drivers import utils as driver_utils

LOG = log.getLogger(__name__)

# Transport protocol constants (matching Redfish specification values)
TRANSPORT_HTTP = 'HTTP'
TRANSPORT_NFS = 'NFS'
TRANSPORT_CIFS = 'CIFS'

# Last Ironic-published agent media, available for a later ramdisk handoff.
_AGENT_ISO = 'redfish_agent_iso'
_AGENT_CONFIG = 'redfish_agent_config'

REQUIRED_PROPERTIES = {
    'deploy_kernel': _("URL or Glance UUID of the deployment kernel. "
                       "Required if deploy_iso is not set."),
    'deploy_ramdisk': _("URL or Glance UUID of the ramdisk that is mounted at "
                        "boot time. Required if deploy_iso is not set."),
    'deploy_iso': _("URL or Glance UUID of the deployment ISO to use. "
                    "Required if deploy_kernel/deploy_ramdisk are not set.")
}

OPTIONAL_PROPERTIES = {
    'config_via_removable': _("Boolean value to indicate whether or not the "
                              "driver should use virtual media USB or floppy "
                              "device for passing configuration information "
                              "to the ramdisk. Defaults to False. Optional."),
    'kernel_append_params': driver_utils.KERNEL_APPEND_PARAMS_DESCRIPTION %
    {'option_group': 'redfish'},
    'bootloader': _("URL or Glance UUID  of the EFI system partition "
                    "image containing EFI boot loader. This image will be "
                    "used by ironic when building UEFI-bootable ISO "
                    "out of kernel and ramdisk. Required for UEFI "
                    "when deploy_iso is not provided."),
    'external_http_url': _("External URL that is used when the image could "
                           "be served outside of the provisioning network. "
                           "If set it will have priority over the following "
                           "configs: CONF.deploy.external_http_url and "
                           "CONF.deploy.http_url. Defaults to None."),
    'vmedia_transport_protocol': _("Override transport protocol "
                                   "selection. Valid values: 'HTTP', "
                                   "'NFS' (NFSv3), 'CIFS'. If not set, "
                                   "HTTP is used by default. NFS does not "
                                   "send credentials; CIFS credentials are "
                                   "configured via [cifs] options.")
}

RESCUE_PROPERTIES = {
    'rescue_kernel': _('URL or Glance UUID of the rescue kernel. Required for '
                       'rescue mode if rescue_iso is not set.'),
    'rescue_ramdisk': _('URL or Glance UUID of the rescue ramdisk with agent '
                        'that is used at node rescue time. Required for '
                        'rescue mode if rescue_iso is not set.'),
    'rescue_iso': _("URL or Glance UUID of the rescue ISO to use. Required "
                    "for rescue mode if rescue_kernel/rescue_ramdisk are "
                    "not set.")
}

COMMON_PROPERTIES = REQUIRED_PROPERTIES.copy()
COMMON_PROPERTIES.update(driver_utils.OPTIONAL_PROPERTIES)
COMMON_PROPERTIES.update(OPTIONAL_PROPERTIES)
COMMON_PROPERTIES.update(RESCUE_PROPERTIES)

IMAGE_SUBDIR = 'redfish'


def _parse_driver_info(node):
    """Gets the driver specific Node deployment info.

    This method validates whether the 'driver_info' property of the
    supplied node contains the required or optional information properly
    for this driver to deploy images to the node.

    :param node: a target node of the deployment
    :returns: the driver_info values of the node.
    :raises: MissingParameterValue, if any of the required parameters are
        missing.
    :raises: InvalidParameterValue, if any of the parameters have invalid
        value.
    """
    mode = deploy_utils.rescue_or_deploy_mode(node)
    if not deploy_utils.needs_agent_ramdisk(node, mode=mode):
        # Ramdisk deploy does not need an agent, nor does it support any other
        # options. Skipping.
        return {'can_provide_config': False}

    d_info = node.driver_info

    iso_param = f'{mode}_iso'
    iso_ref = driver_utils.get_agent_iso(node, deprecated_prefix='redfish',
                                         mode=mode)
    if iso_ref is not None:
        deploy_info = {iso_param: iso_ref}
        can_config = False
    else:
        # There was never a deprecated prefix for kernel/ramdisk
        deploy_info = driver_utils.get_agent_kernel_ramdisk(node, mode)

        error_msg = _("Error validating Redfish virtual media. Some "
                      "parameters were missing in node's driver_info")

        deploy_utils.check_for_missing_params(deploy_info, error_msg)
        can_config = True

    deploy_info.update(
        {option: d_info.get(option, getattr(CONF.conductor, option, None))
         for option in OPTIONAL_PROPERTIES})

    deploy_info['bootloader'] = driver_utils.get_field(
        node, 'bootloader', use_conf=True)

    if (d_info.get('config_via_removable') is None
            and d_info.get('config_via_floppy') is not None):
        LOG.warning('The config_via_floppy driver_info option is deprecated, '
                    'use config_via_removable for node %s', node.uuid)
        deploy_info['config_via_removable'] = d_info['config_via_floppy']

    deploy_info.update(redfish_utils.parse_driver_info(node))
    # Configuration can be provided in one of two cases:
    # 1) A removable disk is requested.
    # 2) An ISO is built from a kernel/initramfs pair.
    deploy_info['can_provide_config'] = \
        deploy_info.get('config_via_removable') or can_config

    return deploy_info


def _parse_instance_info(node):
    """Gets the instance specific Node deployment info.

    This method validates whether the 'instance_info' property of the
    supplied node contains the required or optional information properly
    for this driver to deploy images to the node.

    :param node: a target node of the deployment
    :returns:  the instance_info values of the node.
    :raises: InvalidParameterValue, if any of the parameters have invalid
        value.
    """
    deploy_info = node.instance_info.copy()

    # NOTE(etingof): this method is currently no-op, here for completeness
    return deploy_info


def _test_retry(exception):
    if isinstance(exception, sushy.exceptions.ServerSideError):
        # On some Dell hw, the eject media may still be in progress
        # https://storyboard.openstack.org/#!/story/2008504
        # NOTE(cid): node_uuid is only set by the insert handler below, but
        # _test_retry also guards _get_vmedia_resources, whose sushy errors
        # have none, so read it defensively rather than raising AttributeError.
        LOG.warning("Virtual media operation failed for node %(node)s, "
                    "will retry after 3 seconds: %(error)s",
                    {'node': getattr(exception, 'node_uuid', None),
                     'error': exception})
        return True
    return False


def _has_vmedia_via_systems(system):
    """Indicates if virtual media is available through Systems

    :param system: A redfish System object
    :return: True if the System has virtual media, else False
    """
    try:
        system.virtual_media
        return True
    except sushy.exceptions.MissingAttributeError:
        return False
    except AttributeError:
        # NOTE(wncslln): In case of older versions of sushy are
        # used.
        return False


def _has_vmedia_via_manager(manager):
    """Indicates if virtual media is available in the Manager

    :param manager: A redfish System object
    :return: True if the System has virtual media, else False
    """
    try:
        manager.virtual_media
        return True
    except sushy.exceptions.MissingAttributeError:
        return False


def _get_vmedia(task, managers):
    """GET virtual media details

    :param task: A task from Task   Manager.
    :param managers: A list of System managers.
    :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
        found on the node.
    """

    err_msgs = []
    vmedia_list = []
    system = redfish_utils.get_system(task.node)
    if _has_vmedia_via_systems(system):
        vmedia_get = _get_vmedia_resources(task, system, err_msgs)
        if vmedia_get:
            for vmedia in vmedia_get:
                media_type_list = []
                for media_type in vmedia.media_types:
                    media_type_list.append(media_type.value)

                media = {
                    "media_types": media_type_list,
                    "inserted": vmedia.inserted,
                    "image": vmedia.image
                }
                vmedia_list.append(media)
            return vmedia_list
    else:
        for manager in managers:
            vmedia_get = _get_vmedia_resources(task, manager, err_msgs)
            if vmedia_get:
                for vmedia in vmedia_get:
                    media_type_list = []
                    for media_type in vmedia.media_types:
                        media_type_list.append(media_type.value)

                    media = {
                        "media_types": media_type_list,
                        "inserted": vmedia.inserted,
                        "image": vmedia.image
                    }
                    vmedia_list.append(media)
                return vmedia_list
    if err_msgs:
        exc_msg = ("All virtual media GET attempts failed. "
                   "Most recent error: ", err_msgs[-1])
    else:
        exc_msg = 'No suitable virtual media device found'
    raise exception.InvalidParameterValue(exc_msg)


def _insert_vmedia(task, managers, boot_url, boot_device,
                   username=None, password=None, preserve_existing=False):
    """Insert bootable ISO image into virtual CD or DVD

    :param task: A task from TaskManager.
    :param managers: A list of System managers.
    :param boot_url: URL to a bootable ISO image
    :param boot_device: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY`
    :param username: Optional username for image access authentication.
    :param password: Optional password for image access authentication.
    :param preserve_existing: Only use a free slot and preserve inserted media.
    :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
        found on the node.
    """
    err_msgs = []
    insertion_options = (
        {'preserve_existing': True} if preserve_existing else {})
    system = redfish_utils.get_system(task.node)
    if _has_vmedia_via_systems(system):
        # A ServerSideError surviving the retries means this resource failed;
        # the error is already recorded in err_msgs.
        try:
            inserted = _insert_vmedia_in_resource(task, system, boot_url,
                                                  boot_device, err_msgs,
                                                  username=username,
                                                  password=password,
                                                  **insertion_options)
        except sushy.exceptions.ServerSideError:
            inserted = False
        if inserted:
            return
    else:
        for manager in managers:
            # On a surviving ServerSideError, try the next manager.
            try:
                inserted = _insert_vmedia_in_resource(task, manager, boot_url,
                                                      boot_device, err_msgs,
                                                      username=username,
                                                      password=password,
                                                      **insertion_options)
            except sushy.exceptions.ServerSideError:
                continue
            if inserted:
                return

    if err_msgs:
        if len(err_msgs) == 1 or err_msgs[0] == err_msgs[-1]:
            exc_msg = _("Virtual media mount failed for node %(node)s "
                        "with image %(url)s. Error: %(error)s") % {
                'node': task.node.uuid,
                'url': boot_url,
                'error': err_msgs[0]
            }
        else:
            exc_msg = _("Virtual media mount failed for node %(node)s "
                        "with image %(url)s after multiple attempts. "
                        "First error: %(first)s. "
                        "Last error: %(last)s") % {
                'node': task.node.uuid,
                'url': boot_url,
                'first': err_msgs[0],
                'last': err_msgs[-1]
            }
    else:
        exc_msg = _('No suitable virtual media device found for node '
                    '%(node)s to mount image %(url)s') % {
            'node': task.node.uuid,
            'url': boot_url
        }
    raise exception.InvalidParameterValue(exc_msg)


def _deployment_media(task, managers):
    """Read all devices in the same discovery path used for insertion."""
    system = redfish_utils.get_system(task.node)
    resources = [system] if _has_vmedia_via_systems(system) else managers
    devices = []
    errors = []
    for resource in resources:
        members = _get_vmedia_resources(task, resource, errors)
        if members is None:
            raise exception.InstanceDeployFailure(
                _('Cannot inspect deployment virtual media for node %s')
                % task.node.uuid)
        devices.extend(members)
    if not devices:
        raise exception.InstanceDeployFailure(
            _('No virtual media devices found for node %s') % task.node.uuid)
    return devices


@tenacity.retry(
    retry=tenacity.retry_if_exception_type(exception.TemporaryFailure),
    stop=tenacity.stop_after_attempt(10), wait=tenacity.wait_fixed(3),
    reraise=True)
def _eject_deployment_media(task, managers, owned_urls):
    """Release only recorded deployment media, preserving unrelated slots."""
    devices = _deployment_media(task, managers)
    # Validate the whole set before changing any device. Unknown state is not
    # proof that a device is empty, including on first deployment/adoption.
    for device in devices:
        device.refresh(force=True)
        if device.inserted is not False and not device.image:
            raise exception.InstanceDeployFailure(
                _('Cannot determine the identity of inserted virtual media '
                  'on node %s') % task.node.uuid)
        if (not owned_urls and device.inserted is not False
                and device.image not in owned_urls):
            raise exception.InstanceDeployFailure(
                _('Unowned or unknown virtual media prevents deployment '
                  'of node %s') % task.node.uuid)
    for device in devices:
        if device.inserted is not False and device.image in owned_urls:
            device.eject_media()
            device.refresh(force=True)
            if device.inserted is not False:
                raise exception.TemporaryFailure()


def _durable_devices(task, managers):
    devices = _deployment_media(task, managers)
    for device in devices:
        device.refresh(force=True)
        if (device.inserted is not False
                and (device.inserted is not True or not device.image)):
            raise exception.InstanceDeployFailure(
                _('Cannot identify inserted durable deployment media'))
    return devices


def _owned_media_hashes(identity):
    return {identity['boot_media_sha256'],
            identity['configuration_media_sha256']}


@tenacity.retry(
    retry=tenacity.retry_if_exception_type(exception.TemporaryFailure),
    stop=tenacity.stop_after_attempt(10), wait=tenacity.wait_fixed(3),
    reraise=True)
def _eject_durable_media(task, managers, identity):
    devices = _durable_devices(task, managers)
    owned = _owned_media_hashes(identity)
    for device in devices:
        if (device.inserted is True
                and ramdisk_media.fingerprint(device.image) in owned):
            device.eject_media()
            device.refresh(force=True)
            if device.inserted is not False:
                raise exception.TemporaryFailure()


@tenacity.retry(
    retry=tenacity.retry_if_exception_type(exception.TemporaryFailure),
    stop=tenacity.stop_after_attempt(10), wait=tenacity.wait_fixed(3),
    reraise=True)
def _wait_for_durable_media(task, managers, identity):
    inserted = {ramdisk_media.fingerprint(device.image)
                for device in _durable_devices(task, managers)
                if device.inserted is True}
    if not _owned_media_hashes(identity).issubset(inserted):
        raise exception.TemporaryFailure()


@tenacity.retry(
    retry=tenacity.retry_if_exception_type(exception.TemporaryFailure),
    stop=tenacity.stop_after_attempt(10), wait=tenacity.wait_fixed(3),
    reraise=True)
def _wait_for_deployment_media(task, managers, expected_urls):
    """Do not power on until both InsertMedia operations are observable."""
    inserted = set()
    for device in _deployment_media(task, managers):
        device.refresh(force=True)
        if device.inserted is True:
            inserted.add(device.image)
    if not expected_urls.issubset(inserted):
        raise exception.TemporaryFailure()


def _vmedia_is_occupied(device):
    device.refresh(force=True)
    return device.inserted is not False


@tenacity.retry(retry=tenacity.retry_if_exception(_test_retry),
                stop=tenacity.stop_after_attempt(3),
                wait=tenacity.wait_fixed(3),
                reraise=True)
def _insert_vmedia_in_resource(task, resource, boot_url, boot_device,
                               err_msgs, username=None, password=None,
                               preserve_existing=False):
    """Insert virtual media from a given redfish resource (System/Manager)

    :param task: A task from TaskManager.
    :param resource: A redfish resource either a System or Manager.
    :param boot_url: URL to a bootable ISO image
    :param boot_device: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY`
    :param err_msgs: A list that will contain all errors found
    :param username: Optional username for image access authentication.
    :param password: Optional password for image access authentication.
    :param preserve_existing: Only use a free slot and preserve inserted media.
    :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
        found on the node.
    """
    # Get acceptable virtual media IDs from the boot interface
    # This allows vendor-specific implementations to restrict which
    # virtual media devices can be used
    try:
        acceptable_id = task.driver.boot._get_acceptable_media_id(task,
                                                                  resource)
    except AttributeError:
        LOG.warning("Boot interface %s does not implement "
                    "_get_acceptable_media_id method. This method should be "
                    "implemented for compatibility.",
                    task.driver.boot.__class__.__name__)
        acceptable_id = None

    # NOTE(cid): some BMCs (observed on Dell iDRAC) keep reporting media as
    # inserted for a short window after a successful eject. Since the ISO URL
    # is derived from the node UUID, that stale URL matches the one we are
    # about to insert, so trusting it would skip the insert and the node would
    # boot with nothing mounted. Eject any media from every usable slot of
    # this device type and re-insert into the first slot; the retry below
    # (story 2008504) covers an eject still in progress edge case.
    if not preserve_existing:
        try:
            _eject_vmedia_from_resource(task, resource, boot_device)
        except sushy.exceptions.SushyError as exc:
            # Best effort; the insert below surfaces/retries real errors.
            LOG.debug("Failed to eject existing boot media for node %(node)s: "
                      "%(exc)s", {'node': task.node.uuid, 'exc': exc})

    for v_media in resource.virtual_media.get_members():
        # Skip virtual media if the ID is not in the acceptable set
        if acceptable_id is not None and v_media.identity != acceptable_id:
            LOG.debug("Boot Interface %(name)s returned %(acceptable_id)s as "
                      "Virtual Media Slot ID, current slot is %(slot)s, "
                      "skipping",
                      {'name': task.driver.boot.__class__.__name__,
                       'acceptable_id': acceptable_id,
                       'slot': v_media.identity})
            continue

        if boot_device not in v_media.media_types:
            # NOTE(janders): this conditional allows v_media that only
            # support DVD MediaType and NOT CD to also be used.
            # if v_media.media_types contains sushy.VIRTUAL_MEDIA_DVD
            # we follow the usual steps of checking if v_media is inserted
            # and if not, attempt to insert it. Otherwise we skip to the
            # next v_media device, if any
            # This is needed to add support to Cisco UCSB and UCSX blades
            # reference: https://bugs.launchpad.net/ironic/+bug/2031595
            if (boot_device == sushy.VIRTUAL_MEDIA_CD
                and sushy.VIRTUAL_MEDIA_DVD in v_media.media_types):
                LOG.debug("While looking for %(requested_device)s virtual "
                          "media device, found %(available_device)s "
                          "instead. Attempting to configure it.",
                          {'requested_device': sushy.VIRTUAL_MEDIA_CD,
                           'available_device': sushy.VIRTUAL_MEDIA_DVD})
            else:
                continue

        # Multi-type devices may advertise both USB and CD capabilities.
        # Configuration media must not replace an occupied boot device, and
        # an unknown insertion state must not be treated as an empty slot.
        if preserve_existing and _vmedia_is_occupied(v_media):
            if v_media.inserted is True and v_media.image == boot_url:
                return True
            continue

        try:
            kwargs = dict(inserted=True, write_protected=True)
            if username:
                kwargs['username'] = username
            if password:
                kwargs['password'] = password
            v_media.insert_media(boot_url, **kwargs)
        # NOTE(janders): On Cisco C845A M8 (and potentially other OpenBMC
        # systems), some virtual media slots only support local/KVM access
        # via WebSocket/NBD and do not have the InsertMedia action.
        # Catch MissingActionError and try the next available device.
        except sushy.exceptions.MissingActionError:
            LOG.info("Virtual media device %(slot)s on node %(node)s does "
                     "not support InsertMedia action, skipping.",
                     {'slot': v_media.identity, 'node': task.node.uuid})
            continue
        # NOTE(janders): On Cisco UCSB and UCSX blades there are several
        # vMedia devices. Some of those are only meant for internal use
        # by CIMC vKVM - attempts to InsertMedia into those will result
        # in BadRequestError. We catch the exception here so that we don't
        # fail out and try the next available device instead, if available.
        except sushy.exceptions.BadRequestError as exc:
            err_msg = ("Inserting virtual media into %(boot_device)s "
                       "failed for node %(node)s, moving to next virtual "
                       "media device, if available. %(exc)s" %
                       {'node': task.node.uuid, 'exc': exc,
                        'boot_device': boot_device})
            err_msgs.append(err_msg)
            LOG.warning(err_msg)
            continue
        except sushy.exceptions.ServerSideError as e:
            # On some Dell hw a just-issued eject may still be in progress, so
            # re-raise (stashing node_uuid for _test_retry) so the decorator
            # retries the insert.
            # https://storyboard.openstack.org/#!/story/2008504
            err_msg = str(e)
            if err_msg not in err_msgs:
                err_msgs.append(err_msg)

            e.node_uuid = task.node.uuid
            raise
        # NOTE(janders): On Cisco C845A M8 (and potentially other systems),
        # attempting to use a virtual media slot that doesn't support remote
        # media insertion may result in HTTP 405 (Method Not Allowed).
        # Catch this and try the next available device.
        # This must come after ServerSideError since it is a subclass of
        # HTTPError.
        except sushy.exceptions.HTTPError as exc:
            if exc.status_code == 405:
                err_msg = ("Inserting virtual media into %(boot_device)s "
                           "failed for node %(node)s, moving to next "
                           "virtual media device, if available. "
                           "%(exc)s" %
                           {'node': task.node.uuid, 'exc': exc,
                            'boot_device': boot_device})
                err_msgs.append(err_msg)
                LOG.warning(err_msg)
                continue
            raise

        LOG.info("Inserted boot media %(boot_url)s into "
                 "%(boot_device)s for node "
                 "%(node)s", {'node': task.node.uuid,
                              'boot_url': boot_url,
                              'boot_device': boot_device})
        return True

    return False


def _eject_vmedia(task, managers, boot_device=None):
    """Eject virtual CDs and DVDs

    :param task: A task from TaskManager.
    :param managers: A list of System managers.
    :param boot_device: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY` or `None` to
        eject everything (default).
    :return: True if any device was ejected, else False
    :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
        found on the node.
    """
    found = False
    system = redfish_utils.get_system(task.node)
    # NOTE(wncslln): we will attempt to eject virtual media in Systems
    # and in Managers.
    if _has_vmedia_via_systems(system):
        ejected = _eject_vmedia_from_resource(task, resource=system,
                                              boot_device=boot_device)
        if ejected:
            found = True

    for manager in managers:
        if _has_vmedia_via_manager(manager):
            ejected = _eject_vmedia_from_resource(task, resource=manager,
                                                  boot_device=boot_device)
            if ejected:
                found = True
        continue

    return found


@tenacity.retry(retry=tenacity.retry_if_exception(_test_retry),
                stop=tenacity.stop_after_attempt(3),
                wait=tenacity.wait_fixed(3),
                reraise=True)
def _get_vmedia_resources(task, resource, err_msgs):
    """Get virtual media for a given redfish resource (System/Manager)

    :param task: A task from TaskManager.
    :param resource: A redfish resource either a System or Manager.
    :param err_msgs: A list that will contain all errors found
    """
    LOG.info("Get virtual media details for node=%(node)s",
             {'node': task.node.uuid})

    return resource.virtual_media.get_members()


def _eject_vmedia_from_resource(task, resource, boot_device=None):
    """Eject virtual media from a given redfish resource (System/Manager)

    :param task: A task from TaskManager.
    :param resource: A redfish resource either a System or Manager.
    :param boot_device: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY` or `None` to
        eject everything (default).
    :return: True if any device was ejected, else False
    """
    found = False
    for v_media in resource.virtual_media.get_members():
        if boot_device and boot_device not in v_media.media_types:
            # NOTE(iurygregory): this conditional allows v_media that only
            # support DVD MediaType and NOT CD to also be used.
            # if v_media.media_types contains sushy.VIRTUAL_MEDIA_DVD
            # we follow the usual steps of checking if v_media is inserted
            # and eject it. Otherwise we skip to the
            # next v_media device, if any.
            # This is needed to add support to Cisco UCSB and UCSX blades
            # reference: https://bugs.launchpad.net/ironic/+bug/2039042
            if (boot_device == sushy.VIRTUAL_MEDIA_CD
                and sushy.VIRTUAL_MEDIA_DVD in v_media.media_types):
                LOG.debug('While looking for %(requested_device)s virtual '
                          'media device, found %(available_device)s '
                          'instead. Attempting to use it to eject media.',
                          {'requested_device': sushy.VIRTUAL_MEDIA_CD,
                           'available_device': sushy.VIRTUAL_MEDIA_DVD})
            else:
                continue
        inserted = v_media.inserted
        if inserted:
            v_media.eject_media()
            found = True

        LOG.info("Boot media is%(already)s ejected from "
                 "%(boot_device)s for node %(node)s"
                 "", {'node': task.node.uuid,
                      'already': '' if inserted else ' already',
                      'boot_device': v_media.name})
    return found


def get_vmedia(task):
    """Get the attached virtual CDs and DVDs for a node

        :param task: A task from TaskManager.
        :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
            found on the node.
        """
    LOG.info('Called redfish.boot.get_vmedia, for '
             'node=%(node)s',
             {'node': task.node.uuid})
    system = redfish_utils.get_system(task.node)
    return _get_vmedia(task, system.managers)


def insert_vmedia(task, image_url, device_type):
    """Insert virtual CDs and DVDs

        :param task: A task from TaskManager.
        :param image_url:
        :param device_type: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
            `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY` or `None` to
            eject everything (default).
        :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
            found on the node.
        """
    system = redfish_utils.get_system(task.node)
    _insert_vmedia(task, system.managers, image_url, device_type)


def eject_vmedia(task, boot_device=None):
    """Eject virtual CDs and DVDs

    :param task: A task from TaskManager.
    :param boot_device: sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY` or `None` to
        eject everything (default).
    :raises: InvalidParameterValue, if no suitable virtual CD or DVD is
        found on the node.
    """
    system = redfish_utils.get_system(task.node)
    if _eject_vmedia(task, system.managers, boot_device=boot_device):
        LOG.debug('Cleaning up unused files after ejecting %(dev)s for node '
                  '%(node)s', {'dev': boot_device or 'all devices',
                               'node': task.node.uuid})
        if (boot_device is None
                or boot_device == sushy.VIRTUAL_MEDIA_USBSTICK):
            image_utils.cleanup_disk_image(task, prefix='configdrive')
        if boot_device is None or boot_device == sushy.VIRTUAL_MEDIA_CD:
            image_utils.cleanup_iso_image(task)


def _has_vmedia_device(managers, boot_device, inserted=None, system=None):
    """Indicate if device exists at any of the managers or system

    :param managers: A list of System managers.
    :param boot_device: One or more sushy boot device e.g. `VIRTUAL_MEDIA_CD`,
        `VIRTUAL_MEDIA_DVD` or `VIRTUAL_MEDIA_FLOPPY`. Several devices are
        checked in the given order.
    :param inserted: If not None, only return a device with a matching
        inserted status.
    :return: The device that could be found or False.
    """
    if not isinstance(boot_device, list):
        boot_device = [boot_device]

    for dev in boot_device:
        if _has_vmedia_via_systems(system):
            for v_media in system.virtual_media.get_members():
                if dev not in v_media.media_types:
                    continue
                if (inserted is not None
                        and bool(v_media.inserted) is not inserted):
                    continue
                return dev
        else:
            for manager in managers:
                for v_media in manager.virtual_media.get_members():
                    if dev not in v_media.media_types:
                        continue
                    if (inserted is not None
                            and bool(v_media.inserted) is not inserted):
                        continue
                    return dev
    return False


def _parse_deploy_info(node):
    """Gets the instance and driver specific Node deployment info.

    This method validates whether the 'instance_info' and 'driver_info'
    property of the supplied node contains the required information for
    this driver to deploy images to the node.

    :param node: a target node of the deployment
    :returns: a dict with the instance_info and driver_info values.
    :raises: MissingParameterValue, if any of the required parameters are
        missing.
    :raises: InvalidParameterValue, if any of the parameters have invalid
        value.
    """
    deploy_info = {}
    deploy_info.update(deploy_utils.get_image_instance_info(node))
    deploy_info.update(_parse_driver_info(node))
    deploy_info.update(_parse_instance_info(node))

    return deploy_info


def _detect_supported_transport_protocols(task, managers, boot_device):
    """Detect supported transport protocols from VirtualMedia resources.

    Queries Redfish VirtualMedia resources to determine what transport
    protocols the BMC supports.

    .. note::
       This function attempts to predict which virtual media device will
       be used by matching boot_device type (including CD/DVD fallback),
       which mirrors the logic in _insert_vmedia_in_resource. However,
       _insert_vmedia_in_resource has additional complexity (retries,
       acceptable_id filtering) that this function does not replicate.
       In practice, the risk of mismatch is low because both functions
       filter on the same device types.

    :param task: A task from TaskManager.
    :param managers: A list of System managers.
    :param boot_device: sushy boot device
    :returns: List of supported protocol strings.
    """
    supported_protocols = set()
    system = redfish_utils.get_system(task.node)
    resource = None

    if _has_vmedia_via_systems(system):
        resource = system
    else:
        for manager in managers:
            if _has_vmedia_via_manager(manager):
                resource = manager
                break

    if not resource:
        LOG.debug("No virtual media resource found for node %s, "
                  "defaulting to HTTP", task.node.uuid)
        return ['HTTP']

    try:
        for v_media in resource.virtual_media.get_members():
            # Skip devices that don't match the requested boot_device,
            # unless a CD request can be satisfied by a DVD.
            media_types = getattr(v_media, 'media_types', [])
            if (boot_device not in media_types
                and not (boot_device == sushy.VIRTUAL_MEDIA_CD
                         and sushy.VIRTUAL_MEDIA_DVD in media_types)):
                continue

            protocols = None
            if hasattr(v_media, 'transfer_protocol_type'):
                protocols = getattr(v_media, 'transfer_protocol_type', None)
                if isinstance(protocols, list):
                    supported_protocols.update(protocols)
                elif protocols:
                    supported_protocols.add(protocols)
                continue

            raw_data = getattr(v_media, 'raw', None)
            if isinstance(raw_data, dict):
                actions = raw_data.get('Actions', {})
                insert_media = actions.get('#VirtualMedia.InsertMedia', {})
                transfer_protocols = insert_media.get(
                    'TransferProtocolType@Redfish.AllowableValues', [])
                if transfer_protocols:
                    supported_protocols.update(transfer_protocols)

                if 'TransferProtocolType' in raw_data:
                    protocols = raw_data['TransferProtocolType']
                    if isinstance(protocols, list):
                        supported_protocols.update(protocols)
                    elif protocols:
                        supported_protocols.add(protocols)
    except (sushy.exceptions.MissingAttributeError,
            sushy.exceptions.InvalidAttributeError) as e:
        LOG.debug("Could not detect transport protocols from VirtualMedia "
                  "for node %(node)s: %(error)s. Defaulting to HTTP.",
                  {'node': task.node.uuid, 'error': e})
    except (AttributeError, KeyError, TypeError) as e:
        LOG.warning("Unexpected error detecting transport protocols from "
                    "VirtualMedia for node %(node)s: %(error)s. "
                    "Defaulting to HTTP.",
                    {'node': task.node.uuid, 'error': e},
                    exc_info=True)

    normalized = {p.upper() if isinstance(p, str) else str(p).upper()
                  for p in supported_protocols}

    # Always include HTTP as a supported protocol fallback.
    normalized.add(TRANSPORT_HTTP)

    return sorted(list(normalized))


def _select_transport_protocol(task, supported_protocols):
    """Select the transport protocol for virtual media.

    Returns the explicitly configured protocol from driver_info, or
    defaults to HTTP. NFS and CIFS are only used when explicitly set
    via driver_info[vmedia_transport_protocol].

    :param task: A task from TaskManager.
    :param supported_protocols: List of protocols supported by the BMC.
    :returns: Selected protocol string ('HTTP', 'NFS', or 'CIFS').
    :raises: InvalidParameterValue if driver_info override is not
        supported by the BMC or required configuration is missing.
    """
    node = task.node
    supported_upper = [p.upper() for p in supported_protocols]

    override = node.driver_info.get('vmedia_transport_protocol')
    if override:
        override_upper = override.upper()
        if override_upper not in supported_upper:
            raise exception.InvalidParameterValue(
                _("Node %(node)s requested transport protocol %(proto)s "
                  "via driver_info, but BMC only supports %(supported)s.")
                % {'node': node.uuid, 'proto': override_upper,
                   'supported': supported_upper})

        # Validate that required configuration exists for the protocol
        if override_upper == TRANSPORT_NFS:
            if not CONF.nfs.base_url or not CONF.nfs.share_path:
                raise exception.InvalidParameterValue(
                    _("NFS transport protocol requested for node %(node)s "
                      "but [nfs]base_url and [nfs]share_path are not both "
                      "configured.") % {'node': node.uuid})
        elif override_upper in (TRANSPORT_CIFS, 'SMB'):
            if not CONF.cifs.base_url or not CONF.cifs.share_path:
                raise exception.InvalidParameterValue(
                    _("CIFS transport protocol requested for node %(node)s "
                      "but [cifs]base_url and [cifs]share_path are not both "
                      "configured.") % {'node': node.uuid})

        LOG.debug("Using driver_info transport protocol %s for node %s",
                  override_upper, node.uuid)
        return override_upper

    LOG.debug("Using HTTP transport protocol (default) for node %s",
              node.uuid)
    return TRANSPORT_HTTP


class RedfishVirtualMediaBoot(base.BootInterface):
    """Virtual media boot interface over Redfish.

    Virtual Media allows booting the system from the "virtual"
    CD/DVD drive containing the user image that BMC "inserts"
    into the drive.

    The CD/DVD images must be in ISO format and (depending on
    BMC implementation) could be pulled over HTTP, served as
    iSCSI targets or NFS volumes.

    The baseline boot workflow looks like this:

    1. Pull kernel, ramdisk and ESP (FAT partition image with EFI boot
       loader) images (ESP is only needed for UEFI boot)
    2. Create bootable ISO out of images (#1), push it to Glance and
       pass to the BMC as Swift temporary URL
    3. Optionally create floppy image with desired system configuration data,
       push it to Glance and pass to the BMC as Swift temporary URL
    4. Insert CD/DVD and (optionally) floppy images and set proper boot mode

    For building deploy or rescue ISO, redfish boot interface uses
    `deploy_kernel`/`deploy_ramdisk` or `rescue_kernel`/`rescue_ramdisk`
    properties from `[instance_info]` or `[driver_info]`.

    For building boot (user) ISO, redfish boot interface seeks `kernel_id`
    and `ramdisk_id` properties in the Glance image metadata found in
    `[instance_info]image_source` node property.
    """

    capabilities = ['iscsi_volume_boot', 'ramdisk_boot',
                    'ramdisk_boot_configdrive', 'ramdisk_durable_media']

    def get_properties(self):
        """Return the properties of the interface.

        :returns: dictionary of <property name>:<property description> entries.
        """
        return REQUIRED_PROPERTIES

    def _validate_driver_info(self, task):
        """Validate the prerequisites for virtual media based boot.

        This method validates whether the 'driver_info' property of the
        supplied node contains the required information for this driver.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue if any parameters are incorrect
        :raises: MissingParameterValue if some mandatory information
            is missing on the node
        """
        node = task.node

        _parse_driver_info(node)
        # Issue the deprecation warning if needed
        driver_utils.get_agent_iso(node, deprecated_prefix='redfish')

    def _validate_instance_info(self, task):
        """Validate instance image information for the task's node.

        This method validates whether the 'instance_info' property of the
        supplied node contains the required information for this driver.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue if any parameters are incorrect
        :raises: MissingParameterValue if some mandatory information
            is missing on the node
        """
        node = task.node

        # NOTE(dtantsur): if we're are writing an image with local boot
        # the boot interface does not care about image parameters and
        # must not validate them.
        if (not task.driver.storage.should_write_image(task)
                or deploy_utils.get_boot_option(node) == 'local'):
            return

        d_info = _parse_deploy_info(node)
        deploy_utils.validate_image_properties(task, d_info)

    def _validate_vendor(self, task, managers):
        """Validates vendor specific requirements for the task's node.

        :param task: a TaskManager instance containing the node to act on.
        :param managers: Redfish managers for Redfish system associated
            with node.
        :raises: InvalidParameterValue if vendor not supported
        """
        vendor = task.node.properties.get('vendor')
        if not vendor:
            return

        if 'Dell' in vendor.split():
            # Check if iDRAC fw >= 6.00.00.00 that supports virtual media boot
            bmc_manager = [m for m in managers
                           if m.manager_type == sushy.MANAGER_TYPE_BMC]
            if bmc_manager:
                fwv = bmc_manager[0].firmware_version.split('.')
                if int(fwv[0]) in [6, 7]:
                    return
            # NOTE(TheJulia) Dell iDRAC10 reverted to 2.x.x.x for versioning
            # and is also incompatible with the stock virtual media code.
            # This may be fixed one day, but in the mean time, but the error
            # provides specific guidance now.
            raise exception.InvalidParameterValue(
                _("The %(iface)s boot interface is not suitable for node "
                  "%(node)s with vendor %(vendor)s and BMC version %(fwv)s, "
                  "the interface only supports iDRAC9 versions between "
                  "6.0.0.0 and 7.x.x.x. Other versions are incompatible by "
                  "default and you should use the idrac-redfish-virtual"
                  "-media boot interface instead")
                % {'iface': task.node.get_interface('boot'),
                   'node': task.node.uuid, 'vendor': vendor,
                   'fwv': bmc_manager[0].firmware_version})

    def _get_acceptable_media_id(self, task, resource):
        """Get acceptable virtual media IDs for the resource.

        This method can be overridden by vendor-specific implementations
        to return specific virtual media IDs that should be used.

        :param task: A TaskManager instance containing the node to act on.
        :param resource: A redfish resource (System or Manager) containing
            virtual media.
        :returns: An acceptable virtual media ID, or None if any ID
            is acceptable.
        """
        return None

    def validate(self, task):
        """Validate the deployment information for the task's node.

        This method validates whether the 'driver_info' and/or 'instance_info'
        properties of the task's node contains the required information for
        this interface to function.

        :param task: A TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue on malformed parameter(s)
        :raises: MissingParameterValue on missing parameter(s)
        """
        if (ramdisk_media.requested(task.node)
                and task.node.instance_info.get('ramdisk_media_cleanup')
                is not True and CONF.redfish.use_swift):
            raise exception.InvalidParameterValue(
                _('Durable media requires stable local HTTP publications'))
        self._validate_driver_info(task)
        self._validate_instance_info(task)

    def validate_inspection(self, task):
        """Validate that the node has required properties for inspection.

        :param task: A TaskManager instance with the node being checked
        :raises: MissingParameterValue if node is missing one or more required
            parameters
        """
        # No unmanaged fallback for virtual media
        self._validate_driver_info(task)

    def prepare_ramdisk(self, task, ramdisk_params):
        """Prepares the boot of deploy or rescue ramdisk over virtual media.

        This method prepares the boot of the deploy or rescue ramdisk after
        reading relevant information from the node's driver_info and
        instance_info.

        :param task: A task from TaskManager.
        :param ramdisk_params: the parameters to be passed to the ramdisk.
        :returns: None
        :raises: MissingParameterValue, if some information is missing in
            node's driver_info or instance_info.
        :raises: InvalidParameterValue, if some information provided is
            invalid.
        :raises: IronicException, if some power or set boot boot device
            operation failed on the node.
        """
        node = task.node
        if not driver_utils.need_prepare_ramdisk(node):
            return

        d_info = _parse_driver_info(node)
        system = redfish_utils.get_system(task.node)
        managers = system.managers

        self._validate_vendor(task, managers)

        if manager_utils.is_fast_track(task):
            if _has_vmedia_device(managers, sushy.VIRTUAL_MEDIA_CD,
                                  inserted=True, system=system):
                LOG.debug('Fast track operation for node %s, not inserting '
                          'any devices', node.uuid)
                return
            else:
                LOG.warning('Fast track is possible for node %s, but no ISO '
                            'is currently inserted! Proceeding with '
                            'normal operation.', node.uuid)

        # NOTE(TheJulia): Since we're deploying, cleaning, or rescuing,
        # with virtual media boot, we should generate a token!
        # However, we don't have a way to inject it with a pre-built ISO
        # if a removable disk is not used.
        can_config = d_info.pop('can_provide_config', True)
        if can_config:
            manager_utils.add_secret_token(node, pregenerated=True)
            node.save()
            ramdisk_params['ipa-agent-token'] = \
                node.driver_internal_info['agent_secret_token']

        manager_utils.node_power_action(task, states.POWER_OFF)

        deploy_nic_mac = deploy_utils.get_single_nic_with_vif_port_id(task)
        if deploy_nic_mac is not None:
            ramdisk_params['BOOTIF'] = deploy_nic_mac
        if CONF.debug and 'ipa-debug' not in ramdisk_params:
            ramdisk_params['ipa-debug'] = '1'

        # NOTE(TheJulia): This is a mandatory setting for virtual media
        # based deployment operations.
        ramdisk_params['boot_method'] = 'vmedia'

        config_via_removable = d_info.get('config_via_removable')
        if config_via_removable:

            removable = _has_vmedia_device(
                managers,
                # Prefer USB devices since floppies are outdated
                [sushy.VIRTUAL_MEDIA_USBSTICK, sushy.VIRTUAL_MEDIA_FLOPPY],
                system=system)
            if removable:
                floppy_ref = image_utils.prepare_floppy_image(
                    task, params=ramdisk_params)
                if not CONF.redfish.use_swift:
                    node.set_driver_internal_info(_AGENT_CONFIG, floppy_ref)
                    node.save()

                _eject_vmedia(task, managers, removable)
                _insert_vmedia(task, managers, floppy_ref, removable)

                LOG.info('Inserted virtual %(type)s device with configuration'
                         ' for node %(node)s',
                         {'node': task.node.uuid, 'type': removable})

            else:
                LOG.warning('Config via a removable device is requested, but '
                            'virtual USB and floppy devices are not '
                            'available on node %(node)s',
                            {'node': task.node.uuid})

        mode = deploy_utils.rescue_or_deploy_mode(node)

        supported_protocols = _detect_supported_transport_protocols(
            task, managers, sushy.VIRTUAL_MEDIA_CD)
        selected_protocol = _select_transport_protocol(
            task, supported_protocols)

        common_utils.set_node_nested_field(
            task.node, 'driver_internal_info',
            'vmedia_transport_protocol', selected_protocol)
        task.node.save()

        iso_ref = image_utils.prepare_deploy_iso(task, ramdisk_params,
                                                 mode, d_info)
        if (selected_protocol.upper() in ('HTTP', 'HTTPS')
                and not CONF.redfish.use_swift):
            # Fast-track cleanup deliberately leaves this medium inserted.
            # Record its exact URL before insertion so a later durable live
            # deployment can retire it without claiming unrelated media.
            node.set_driver_internal_info(_AGENT_ISO, iso_ref)
            node.save()

        username = None
        password = None
        if selected_protocol.upper() in ('CIFS', 'SMB'):
            cifs_pub = image_publisher.CIFSPublisher()
            username, password = cifs_pub.get_credentials()

        _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_CD)
        _insert_vmedia(task, managers, iso_ref, sushy.VIRTUAL_MEDIA_CD,
                       username=username, password=password)

        del managers

        boot_mode_utils.sync_boot_mode(task)

        self._apply_boot_device(task, boot_devices.CDROM)

        LOG.debug("Node %(node)s is set to boot from "
                  "%(device)s", {'node': task.node.uuid,
                                 'device': boot_devices.CDROM})

    def clean_up_ramdisk(self, task):
        """Cleans up the boot of ironic ramdisk.

        This method cleans up the environment that was setup for booting the
        deploy ramdisk.

        :param task: A task from TaskManager.
        :returns: None
        """
        if manager_utils.is_fast_track(task):
            LOG.debug('Fast track operation for node %s, not ejecting '
                      'any devices', task.node.uuid)
            return

        LOG.debug("Cleaning up deploy boot for "
                  "%(node)s", {'node': task.node.uuid})
        manager_utils.node_power_action(task, states.POWER_OFF)
        self._eject_all(task)

    def prepare_instance(self, task):
        """Prepares the boot of instance over virtual media.

        This method prepares the boot of the instance after reading
        relevant information from the node's instance_info.

        The internal logic is as follows:

        - If `boot_option` requested for this deploy is 'local', then set the
          node to boot from disk.
        - Unless `boot_option` requested for this deploy is 'ramdisk', pass
          root disk/partition ID to virtual media boot image
        - Otherwise build boot image, insert it into virtual media device
          and set node to boot from CD.

        :param task: a task from TaskManager.
        :returns: None
        :raises: InstanceDeployFailure, if its try to boot iSCSI volume in
                 'BIOS' boot mode.
        """
        node = task.node

        if ramdisk_media.requested(node):
            self._prepare_durable_media(task)
            return

        boot_option = deploy_utils.get_boot_option(node)
        concurrent = (boot_option == 'ramdisk' and (
            node.instance_info.get('ramdisk_configuration_required') is True
            or 'ramdisk_virtual_media' in node.driver_internal_info))
        if concurrent and not node.instance_info.get('configdrive'):
            raise exception.InstanceDeployFailure(
                _('Required configuration media is missing for node %s')
                % node.uuid)
        if (not concurrent and boot_option == 'ramdisk'
                and node.instance_info.get('configdrive')
                and node.provision_state == states.ACTIVE):
            # Older deployments have no identity records. Adoption must not
            # replace their live media or invent ownership of an occupied slot.
            return
        if concurrent and node.provision_state == states.ACTIVE:
            # Adoption must not replace bytes or interrupt a running guest.
            media = node.driver_internal_info.get('ramdisk_virtual_media', {})
            source = node.instance_info.get('configdrive')
            if (not media.get('boot') or not media.get('configdrive')
                    or (isinstance(source, str) and '://' in source
                        and media.get('configdrive_source') != source)):
                raise exception.InstanceDeployFailure(
                    _('Cannot adopt live configuration media without its '
                      'deployment identity; stop the deployment first'))
            managers = redfish_utils.get_system(node).managers
            _wait_for_deployment_media(
                task, managers, {media['boot'], media['configdrive']})
            return

        self._eject_all(task)

        boot_mode_utils.sync_boot_mode(task)
        boot_mode_utils.configure_secure_boot_if_needed(task)

        iwdi = node.driver_internal_info.get('is_whole_disk_image')
        if boot_option == "local" or iwdi:
            self._apply_boot_device(
                task, boot_devices.DISK, persistent=True)

            LOG.debug("Node %(node)s set to boot from local %(device)s",
                      {'node': task.node.uuid,
                       'device': boot_devices.DISK})
            return

        params = {}

        if boot_option != 'ramdisk':
            root_uuid = node.driver_internal_info.get('root_uuid_or_disk_id')
            if not root_uuid and task.driver.storage.should_write_image(task):
                LOG.warning(
                    "The UUID of the root partition could not be found for "
                    "node %s. Booting instance from disk anyway.", node.uuid)

                self._apply_boot_device(
                    task, boot_devices.DISK, persistent=True)

                return

            params.update(root_uuid=root_uuid)

        managers = redfish_utils.get_system(task.node).managers

        supported_protocols = _detect_supported_transport_protocols(
            task, managers, sushy.VIRTUAL_MEDIA_CD)
        selected_protocol = _select_transport_protocol(
            task, supported_protocols)

        common_utils.set_node_nested_field(
            task.node, 'driver_internal_info',
            'vmedia_transport_protocol', selected_protocol)
        task.node.save()

        deploy_info = _parse_deploy_info(node)
        iso_ref = image_utils.prepare_boot_iso(task, deploy_info, **params)

        if concurrent:
            node.set_driver_internal_info('ramdisk_virtual_media',
                                          {'boot': iso_ref})
            node.save()

        username = None
        password = None
        if selected_protocol.upper() in ('CIFS', 'SMB'):
            cifs_pub = image_publisher.CIFSPublisher()
            username, password = cifs_pub.get_credentials()

        if not concurrent:
            _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_CD)
        _insert_vmedia(task, managers, iso_ref, sushy.VIRTUAL_MEDIA_CD,
                       username=username, password=password,
                       **({'preserve_existing': True} if concurrent else {}))

        if boot_option == 'ramdisk':
            self._attach_configdrive(task, managers)
        if concurrent:
            media = node.driver_internal_info['ramdisk_virtual_media']
            _wait_for_deployment_media(
                task, managers, {media['boot'], media['configdrive']})

        del managers

        self._set_boot_device(task, boot_devices.CDROM, persistent=True)

        LOG.debug("Node %(node)s is set to permanently boot from "
                  "%(device)s", {'node': task.node.uuid,
                                 'device': boot_devices.CDROM})

    def publish_deployment_media(self, task):
        """Publish immutable media without changing any BMC state."""
        node = task.node
        if CONF.redfish.use_swift:
            raise exception.InvalidParameterValue(
                _('Durable media requires stable local HTTP publications'))
        if not node.instance_info.get('boot_iso'):
            raise exception.InvalidParameterValue(
                _('Durable media requires a prebuilt boot ISO'))
        if not node.instance_info.get('configdrive'):
            raise exception.InstanceDeployFailure(
                _('Required configuration media is missing for node %s')
                % node.uuid)
        ramdisk_media.media_id(node)
        ramdisk_media.validate_sources(node)
        boot_url = image_utils.prepare_boot_iso(
            task, _parse_deploy_info(node), atomic=True)
        config_url = image_utils.prepare_configdrive_image(
            task, node.instance_info['configdrive'], atomic=True)
        identity = ramdisk_media.publication_identity(
            node, boot_url, config_url)
        previous = ramdisk_media.acknowledged(node, required=False)
        if previous is not None and previous != identity:
            raise exception.InstanceDeployFailure(
                _('Republished media does not match durable ownership'))
        record = {
            'boot': boot_url, 'configdrive': config_url,
            'configdrive_source': node.instance_info['configdrive'],
            'configuration_source_sha256':
                identity['configuration_source_sha256'],
            'configuration_media_sha256':
                identity['configuration_media_sha256'],
            'identity': identity, 'acknowledged': previous is not None,
        }
        node.set_driver_internal_info(ramdisk_media.RECORD, record)
        node.save()
        return record

    def validate_deployment_media(self, task):
        if task.node.instance_info.get('ramdisk_media_cleanup') is True:
            raise exception.InstanceDeployFailure(
                _('Cannot boot a durable deployment during teardown'))
        identity = ramdisk_media.acknowledged(task.node)
        managers = redfish_utils.get_system(task.node).managers
        _wait_for_durable_media(task, managers, identity)

    def _prepare_durable_media(self, task):
        node = task.node
        if node.instance_info.get('ramdisk_media_cleanup') is True:
            # A cancelled deployment may not have reached acknowledgement.
            # Adopt for teardown without fetching sources or inventing proof;
            # _eject_all requires empty slots when no proof exists.
            identity = ramdisk_media.acknowledged(node, required=False)
            if identity is not None:
                node.set_driver_internal_info(ramdisk_media.RECORD, {
                    'identity': identity, 'acknowledged': True})
                node.save()
            return
        identity = ramdisk_media.acknowledged(node)
        system = redfish_utils.get_system(node)
        managers = system.managers
        if (node.provision_state in (states.ACTIVE, states.ADOPTING)
                and system.power_state == sushy.SYSTEM_POWER_STATE_ON):
            _wait_for_durable_media(task, managers, identity)
            # Restore lost publications without ejecting media, changing boot
            # order, or issuing a power operation against a running guest.
            self.publish_deployment_media(task)
            return
        if system.power_state != sushy.SYSTEM_POWER_STATE_OFF:
            raise exception.InstanceDeployFailure(
                _('Durable media preparation requires stable power state'))
        record = self.publish_deployment_media(task)
        self._retire_agent_media(task, system)
        boot_mode_utils.sync_boot_mode(task)
        boot_mode_utils.configure_secure_boot_if_needed(task)
        _insert_vmedia(task, managers, record['boot'], sushy.VIRTUAL_MEDIA_CD,
                       preserve_existing=True)
        _insert_vmedia(task, managers, record['configdrive'],
                       sushy.VIRTUAL_MEDIA_USBSTICK, preserve_existing=True)
        _wait_for_durable_media(task, managers, identity)
        self._set_boot_device(task, boot_devices.CDROM, persistent=True)

    def _retire_agent_media(self, task, system):
        node = task.node
        records = []
        for key, name in ((_AGENT_ISO, 'boot-%s.iso' % node.uuid),
                          (_AGENT_CONFIG, 'image-%s.img' % node.uuid)):
            previous = node.driver_internal_info.get(key)
            if previous is None:
                continue
            try:
                parsed = urlparse.urlsplit(previous)
                if (not isinstance(previous, str)
                        or parsed.scheme.lower() not in ('http', 'https')
                        or not parsed.hostname
                        or parsed.path.rsplit('/', 1)[-1] != name):
                    raise ValueError()
            except (AttributeError, TypeError, ValueError):
                raise exception.InstanceDeployFailure(
                    _('Recorded agent media does not belong to this node'))
            records.append((key, previous, name))
        if not records:
            return
        if system.power_state != sushy.SYSTEM_POWER_STATE_OFF:
            raise exception.InstanceDeployFailure(
                _('Retiring agent media requires confirmed power-off'))
        _eject_deployment_media(task, system.managers,
                                {url for _key, url, _name in records})
        publisher = image_utils.ImageHandler(node.driver)
        for _key, _url, name in records:
            publisher.unpublish_image(name)
        for key, _url, _name in records:
            node.del_driver_internal_info(key)
        node.save()

    def _attach_configdrive(self, task, managers):
        configdrive = configdrive_utils.get_configdrive_image(task.node)
        if not configdrive:
            return

        if 'ramdisk_boot_configdrive' not in self.capabilities:
            raise exception.InstanceDeployFailure(
                _('Cannot attach a configdrive to node %s, as it is not '
                  'supported in the driver.') % task.node.uuid)

        if (task.node.instance_info.get('ramdisk_configuration_required')
                is not True and 'ramdisk_virtual_media' not in
                task.node.driver_internal_info):
            # Keep the legacy path for existing callers, including deployments
            # created before the durable media identity contract existed.
            _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK)
            cd_ref = image_utils.prepare_configdrive_image(task, configdrive)
            try:
                _insert_vmedia(task, managers, cd_ref,
                               sushy.VIRTUAL_MEDIA_USBSTICK)
            except exception.InvalidParameterValue as exc:
                raise exception.InstanceDeployFailure(
                    _('Cannot attach configuration drive for node %(node)s: '
                      '%(error)s') % {'node': task.node.uuid, 'error': exc})
            return

        cd_ref = image_utils.prepare_configdrive_image(task, configdrive)
        # Persist the source/publication association before asking the BMC to
        # insert. It survives an interrupted InsertMedia response and is also
        # the identity used by BMO's DataImage observation.
        media = task.node.driver_internal_info.get(
            'ramdisk_virtual_media', {}).copy()
        media['configdrive'] = cd_ref
        # Configdrive URLs remain redacted in API responses. Observers can
        # compare these fingerprints without access to driver secrets.
        media['configuration_media_sha256'] = hashlib.sha256(
            cd_ref.encode('utf-8')).hexdigest()
        source = task.node.instance_info.get('configdrive')
        if isinstance(source, str) and '://' in source:
            media['configdrive_source'] = source
            media['configuration_source_sha256'] = hashlib.sha256(
                source.encode('utf-8')).hexdigest()
        task.node.set_driver_internal_info('ramdisk_virtual_media', media)
        task.node.save()
        try:
            _insert_vmedia(task, managers, cd_ref,
                           sushy.VIRTUAL_MEDIA_USBSTICK,
                           preserve_existing=True)
        except exception.InvalidParameterValue as exc:
            raise exception.InstanceDeployFailure(
                _('Cannot attach configuration drive for node %(node)s: '
                  '%(error)s') % {'node': task.node.uuid, 'error': exc})

    def _eject_all(self, task):
        system = redfish_utils.get_system(task.node)
        managers = system.managers

        if ramdisk_media.requested(task.node):
            identity = ramdisk_media.acknowledged(task.node, required=False)
            self._retire_agent_media(task, system)
            if identity is None:
                # The hold barrier prevented this deployment inserting media.
                # Do not invent ownership if another caller bypassed it.
                devices = _deployment_media(task, managers)
                for device in devices:
                    device.refresh(force=True)
                    if device.inserted is not False:
                        raise exception.InstanceDeployFailure(
                            _('Cannot release unacknowledged inserted media'))
            else:
                _eject_durable_media(task, managers, identity)
                # Agent cleanup calls both clean_up_ramdisk and
                # clean_up_instance. Preserve the acknowledged proof between
                # them even if request flags were removed during teardown.
                task.node.set_instance_info(ramdisk_media.IDENTITY, identity)
                task.node.set_instance_info(ramdisk_media.VERSION, 1)
            image_utils.cleanup_disk_image(task, prefix='configdrive')
            image_utils.cleanup_iso_image(task)
            task.node.del_driver_internal_info(ramdisk_media.RECORD)
            task.node.save()
            return

        media = task.node.driver_internal_info.get('ramdisk_virtual_media')
        concurrent = (deploy_utils.get_boot_option(task.node) == 'ramdisk'
                      and task.node.instance_info.get(
                          'ramdisk_configuration_required') is True)
        if media is not None or concurrent:
            owned = {media[key] for key in ('boot', 'configdrive')
                     if media and media.get(key)}
            _eject_deployment_media(task, managers, owned)
            image_utils.cleanup_disk_image(task, prefix='configdrive')
            image_utils.cleanup_iso_image(task)
            task.node.del_driver_internal_info('ramdisk_virtual_media')
            task.node.save()
            return

        _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_CD)
        config_via_removable = (
            task.node.driver_info.get('config_via_removable')
            or task.node.driver_info.get('config_via_floppy')
        )
        if config_via_removable:
            _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK)
            _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_FLOPPY)

            image_utils.cleanup_floppy_image(task)

        boot_option = deploy_utils.get_boot_option(task.node)
        if (boot_option == 'ramdisk'
                and task.node.instance_info.get('configdrive') is not None):
            _eject_vmedia(task, managers, sushy.VIRTUAL_MEDIA_USBSTICK)
            image_utils.cleanup_disk_image(task, prefix='configdrive')

        image_utils.cleanup_iso_image(task)

    def clean_up_instance(self, task):
        """Cleans up the boot of instance.

        This method cleans up the environment that was setup for booting
        the instance.

        :param task: A task from TaskManager.
        :returns: None
        """
        LOG.debug("Cleaning up instance boot for "
                  "%(node)s", {'node': task.node.uuid})
        self._eject_all(task)
        boot_mode_utils.deconfigure_secure_boot_if_needed(task)

    @classmethod
    def _apply_boot_device(cls, task, device, persistent=False):
        """Set boot device with vendor-specific handling.

        Lenovo UEFI systems use an NVRAM-based boot model where
        setting BootSourceOverrideTarget=Hdd maps to a generic
        "Hard Disk" entry that bypasses the Red Hat shim bootloader,
        causing a "Boot Option Restoration" loop.  Skip the DISK
        override entirely and let the UEFI boot order (which already
        contains the shim entry) take effect.

        See https://bugs.launchpad.net/ironic/+bug/2053064

        :param task: a TaskManager instance.
        :param device: the boot device, one of
                       :mod:`ironic.common.boot_devices`.
        :param persistent: Whether to set next-boot, or make the change
            permanent. Default: False.
        :raises: InvalidParameterValue if the validation of the
            ManagementInterface fails.
        """
        vendor = task.node.properties.get('vendor')
        target_boot_mode = boot_mode_utils.get_boot_mode(task.node)
        if (vendor and vendor.lower() == 'lenovo'
                and target_boot_mode == 'uefi'
                and device == boot_devices.DISK and persistent):
            LOG.debug('Skipping persistent boot device setting for '
                      'Lenovo UEFI node %s to allow UEFI boot order '
                      '(with shim bootloader) to take effect',
                      task.node.uuid)
            return

        cls._set_boot_device(task, device, persistent)

    @classmethod
    def _set_boot_device(cls, task, device, persistent=False):
        """Set the boot device for a node.

        This is a hook to allow other boot interfaces, inheriting from standard
        `redfish` boot interface, implement their own weird ways of setting
        boot device.

        :param task: a TaskManager instance.
        :param device: the boot device, one of
                       :mod:`ironic.common.boot_devices`.
        :param persistent: Whether to set next-boot, or make the change
            permanent. Default: False.
        :raises: InvalidParameterValue if the validation of the
            ManagementInterface fails.
        """
        manager_utils.node_set_boot_device(task, device, persistent)

    def validate_rescue(self, task):
        """Validate that the node has required properties for rescue.

        :param task: a TaskManager instance with the node being checked
        :raises: MissingParameterValue if node is missing one or more required
            parameters
        """
        _parse_driver_info(task.node)


class RedfishHttpsBoot(base.BootInterface):
    """A driver which utilizes UefiHttp like virtual media.

    Utilizes the virtual media image build to craft a ISO image to
    signal to remote BMC to boot.

    This interface comes with some constraints. For example, this
    interface is built under the operating assumption that DHCP is
    used. The UEFI Firmware needs to load some base configuration,
    regardless. Also depending on UEFI Firmware, and how it handles
    UefiHttp Boot, additional ISO contents, such as "configuration drive"
    materials might be unavailable. A similar constraint exists with
    ``ramdisk`` deployment.
    """

    capabilities = ['ramdisk_boot']

    def get_properties(self):
        """Return the properties of the interface.

        :returns: dictionary of <property name>:<property description> entries.
        """
        return REQUIRED_PROPERTIES

    def _validate_driver_info(self, task):
        """Validate the prerequisites for Redfish HTTPS based boot.

        This method validates whether the 'driver_info' property of the
        supplied node contains the required information for this driver.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue if any parameters are incorrect
        :raises: MissingParameterValue if some mandatory information
            is missing on the node
        """
        node = task.node

        _parse_driver_info(node)
        # Issue the deprecation warning if needed
        driver_utils.get_agent_iso(node, deprecated_prefix='redfish')

    def _validate_instance_info(self, task):
        """Validate instance image information for the task's node.

        This method validates whether the 'instance_info' property of the
        supplied node contains the required information for this driver.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue if any parameters are incorrect
        :raises: MissingParameterValue if some mandatory information
            is missing on the node
        """
        node = task.node

        # NOTE(dtantsur): if we're are writing an image with local boot
        # the boot interface does not care about image parameters and
        # must not validate them.
        if (not task.driver.storage.should_write_image(task)
                or deploy_utils.get_boot_option(node) == 'local'):
            return

        d_info = _parse_deploy_info(node)
        deploy_utils.validate_image_properties(task, d_info)

    def _validate_hardware(self, task):
        """Validates hardware support.

        :param task: a TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue if vendor not supported
        """
        system = redfish_utils.get_system(task.node)
        if "UefiHttp" not in system.boot.allowed_values:
            raise exception.UnsupportedHardwareFeature(
                node=task.node.uuid,
                feature="UefiHttp boot")

    def validate(self, task):
        """Validate the deployment information for the task's node.

        This method validates whether the 'driver_info' and/or 'instance_info'
        properties of the task's node contains the required information for
        this interface to function.

        :param task: A TaskManager instance containing the node to act on.
        :raises: InvalidParameterValue on malformed parameter(s)
        :raises: MissingParameterValue on missing parameter(s)
        """
        self._validate_hardware(task)
        self._validate_driver_info(task)
        self._validate_instance_info(task)

    def validate_inspection(self, task):
        """Validate that the node has required properties for inspection.

        :param task: A TaskManager instance with the node being checked
        :raises: MissingParameterValue if node is missing one or more required
            parameters
        """
        self._validate_driver_info(task)

    def prepare_ramdisk(self, task, ramdisk_params):
        """Prepares the boot of the agent ramdisk.

        This method prepares the boot of the deploy or rescue ramdisk after
        reading relevant information from the node's driver_info and
        instance_info.

        :param task: A task from TaskManager.
        :param ramdisk_params: the parameters to be passed to the ramdisk.
        :returns: None
        :raises: MissingParameterValue, if some information is missing in
            node's driver_info or instance_info.
        :raises: InvalidParameterValue, if some information provided is
            invalid.
        :raises: IronicException, if some power or set boot boot device
            operation failed on the node.
        """
        node = task.node
        if not driver_utils.need_prepare_ramdisk(node):
            return

        d_info = _parse_driver_info(node)

        if manager_utils.is_fast_track(task):
            LOG.debug('Fast track operation for node %s, not setting up '
                      'a HTTP Boot url', node.uuid)
            return

        can_config = d_info.pop('can_provide_config', True)
        if can_config:
            manager_utils.add_secret_token(node, pregenerated=True)
            node.save()
            ramdisk_params['ipa-agent-token'] = \
                node.driver_internal_info['agent_secret_token']

        manager_utils.node_power_action(task, states.POWER_OFF)

        deploy_nic_mac = deploy_utils.get_single_nic_with_vif_port_id(task)
        if deploy_nic_mac is not None:
            ramdisk_params['BOOTIF'] = deploy_nic_mac
        if CONF.debug and 'ipa-debug' not in ramdisk_params:
            ramdisk_params['ipa-debug'] = '1'

        # NOTE(TheJulia): This is a mandatory setting for virtual media
        # based deployment operations and boot modes similar where we
        # want the ramdisk to consider embedded configuration.
        ramdisk_params['boot_method'] = 'vmedia'

        mode = deploy_utils.rescue_or_deploy_mode(node)

        iso_ref = image_utils.prepare_deploy_iso(task, ramdisk_params,
                                                 mode, d_info)
        boot_mode_utils.sync_boot_mode(task)

        self._set_boot_device(task, boot_devices.UEFIHTTP,
                              http_boot_url=iso_ref)

        LOG.debug("Node %(node)s is set to one time boot from "
                  "%(device)s", {'node': task.node.uuid,
                                 'device': boot_devices.UEFIHTTP})

    def clean_up_ramdisk(self, task):
        """Cleans up the boot of ironic ramdisk.

        This method cleans up the environment that was setup for booting the
        deploy ramdisk.

        :param task: A task from TaskManager.
        :returns: None
        """
        if manager_utils.is_fast_track(task):
            LOG.debug('Fast track operation for node %s, not ejecting '
                      'any devices', task.node.uuid)
            return

        LOG.debug("Cleaning up deploy boot for "
                  "%(node)s", {'node': task.node.uuid})
        self._clean_up(task)

    def prepare_instance(self, task):
        """Prepares the boot of instance over virtual media.

        This method prepares the boot of the instance after reading
        relevant information from the node's instance_info.

        The internal logic is as follows:

        - Cleanup any related files
        - Sync the boot mode with the machine.
        - Configure Secure boot, if required.
        - If local boot, or a whole disk image was deployed,
          set the next boot device as disk.
        - If "ramdisk" is the desired, then the UefiHttp boot
          option is set to the BMC with a request for this to
          be persistent.

        :param task: a task from TaskManager.
        :returns: None
        :raises: InstanceDeployFailure, if its try to boot iSCSI volume in
                 'BIOS' boot mode.
        """
        node = task.node

        self._clean_up(task)

        boot_mode_utils.sync_boot_mode(task)
        boot_mode_utils.configure_secure_boot_if_needed(task)

        boot_option = deploy_utils.get_boot_option(node)
        iwdi = node.driver_internal_info.get('is_whole_disk_image')
        if boot_option == "local" or iwdi:
            RedfishVirtualMediaBoot._apply_boot_device(
                task, boot_devices.DISK, persistent=True)

            LOG.debug("Node %(node)s set to boot from local %(device)s",
                      {'node': task.node.uuid,
                       'device': boot_devices.DISK})
            return

        params = {}

        if boot_option != 'ramdisk':
            root_uuid = node.driver_internal_info.get('root_uuid_or_disk_id')
            if not root_uuid and task.driver.storage.should_write_image(task):
                LOG.warning(
                    "The UUID of the root partition could not be found for "
                    "node %s. Booting instance from disk anyway.", node.uuid)

                RedfishVirtualMediaBoot._apply_boot_device(
                    task, boot_devices.DISK, persistent=True)

                return

            params.update(root_uuid=root_uuid)

        deploy_info = _parse_deploy_info(node)

        iso_ref = image_utils.prepare_boot_iso(task, deploy_info, **params)
        self._set_boot_device(task, boot_devices.UEFIHTTP, persistent=True,
                              http_boot_url=iso_ref)

        LOG.debug("Node %(node)s is set to permanently boot from "
                  "%(device)s", {'node': task.node.uuid,
                                 'device': boot_devices.UEFIHTTP})

    def _clean_up(self, task):
        image_utils.cleanup_iso_image(task)

    def clean_up_instance(self, task):
        """Cleans up the boot of instance.

        This method cleans up the environment that was setup for booting
        the instance.

        :param task: A task from TaskManager.
        :returns: None
        """
        LOG.debug("Cleaning up instance boot for "
                  "%(node)s", {'node': task.node.uuid})
        self._clean_up(task)
        boot_mode_utils.deconfigure_secure_boot_if_needed(task)

    @classmethod
    def _set_boot_device(cls, task, device, persistent=False,
                         http_boot_url=None):
        """Set the boot device for a node.

        This is a hook method which can be used by other drivers based upon
        this class, in order to facilitate vendor specific logic,
        if needed.

        Furthermore, we are not considering a *lack* of a URL as fatal.
        A driver could easily update DHCP and send the message to the BMC.

        :param task: a TaskManager instance.
        :param device: the boot device, one of
                       :mod:`ironic.common.boot_devices`.
        :param persistent: Whether to set next-boot, or make the change
            permanent. Default: False.
        :param http_boot_url: The URL to send to the BMC in order to boot
            the node via UEFIHTTP.
        :raises: InvalidParameterValue if the validation of the
            ManagementInterface fails.
        """

        if http_boot_url:
            common_utils.set_node_nested_field(
                task.node, 'driver_internal_info',
                'redfish_uefi_http_url', http_boot_url)
            task.node.save()
        manager_utils.node_set_boot_device(task, device, persistent)
