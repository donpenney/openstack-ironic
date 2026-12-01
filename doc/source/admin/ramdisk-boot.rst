Booting a Ramdisk or an ISO
===========================

Ironic supports booting a user provided ramdisk or an ISO image (starting with
the Victoria release) instead of deploying a node.
Most commonly this is performed when an instance is booted via PXE, iPXE or
Virtual Media, with the only local storage contents being those in memory.
It is supported by ``pxe``, ``ipxe`` and ``redfish-virtual-media``
boot interfaces.

Configuration
-------------

Ramdisk/ISO boot requires using the ``ramdisk`` deploy interface. It is enabled
by default starting with the Zed release cycle. On an earlier release, it must
be enabled explicitly:

.. code-block:: ini

   [DEFAULT]
   ...
   enabled_deploy_interfaces = direct,ramdisk
   ...

Once enabled and the conductor(s) have been restarted, the interface can
be set upon creation of a new node:

.. code-block:: shell

   baremetal node create --driver <driver> \
       --deploy-interface ramdisk \
       --boot-interface ipxe

or update an existing node:

.. code-block:: shell

   baremetal node set <NODE> --deploy-interface ramdisk

You can also use it with :ref:`redfish virtual media
<redfish-virtual-media-ramdisk>` instead of iPXE.

Alternatively, if the node uses the ``autodetect`` deploy interface, the
ramdisk interface is selected automatically when ``kernel`` and ``ramdisk``
are set in ``instance_info`` (without an ``image_source``), or when
``boot_iso`` is set. To enable this, add ``ramdisk`` to the
``autodetect_deploy_interfaces`` configuration option. See
:ref:`autodetect-deploy` for details.

Required configuration media
----------------------------

A caller that requires configuration before ramdisk boot can set the boolean
``instance_info.ramdisk_configuration_required`` to ``true`` and supply a
configuration drive with the deploy request. The boot interface must advertise
``ramdisk_boot_configdrive``. An unsupported interface or a missing configuration
drive fails before the deployment powers on the instance. The configuration can
be a prebuilt ISO with a guest-specific label and layout; it does not have to use
the OpenStack metadata layout.

For ``redfish-virtual-media``, this opt-in also enables durable ownership of the
boot and configuration media. Both images must be inserted into separate
compatible slots before boot. Occupied slots are preserved, and cleanup ejects
only media recorded for that deployment. Adoption verifies the stored identity
instead of replacing configuration in a running guest. Do not remove the
controller's ``driver_internal_info.ramdisk_virtual_media`` state while the
deployment is active.

Callers that omit the opt-in retain the existing configuration-drive behavior,
including warning-only handling for boot interfaces without configdrive support.
Existing active ramdisk deployments without media identity records are left
untouched during adoption and remain removable through their legacy cleanup
path. Once a deployment has ownership records, those records remain authoritative
until cleanup completes, even if the request flag is removed.

Controller-persisted media ownership
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For recovery beyond Ironic's database, a cooperating controller can additionally
set ``instance_info.ramdisk_media_ownership_version`` to integer ``1`` and supply
a UUID ``instance_info.ramdisk_media_id`` unique to the deployment. Mandatory
configuration remains enabled. This protocol requires disabled automated
cleaning and boot and power interfaces advertising ``ramdisk_durable_media``;
the Redfish virtual-media boot and Redfish power interfaces implement it.
Other consumers retain the existing behavior above. This version requires
prebuilt HTTP(S) boot/configuration sources and stable local HTTP(S)
publications; expiring Swift publication URLs are rejected. Boot images are
cached locally so the BMC does not need to resolve controller-internal names.
Local publication uses atomic replacement, preserving open readers if files
must be restored. If hard-linking from cache is unavailable, allow space for a
staging copy. Interrupted staging files are removed during deployment cleanup.

The ramdisk deploy interface publishes the images, then enters the existing
``deploy hold`` state before insertion or power-on. The non-secret
``driver_internal_info.ramdisk_virtual_media.identity`` describes the node and
deployment UUIDs and the SHA-256 fingerprints of both source URLs and both
published URLs. Raw configdrive URLs continue to be redacted in API responses.
These fingerprints identify URLs and ownership; they are not content checksums.
The caller remains responsible for immutable, verified source artifacts.

The controller must persist the identity outside Ironic, bound to the host and
configuration resource, before copying it to
``instance_info.ramdisk_media_identity`` and requesting ``unhold``. Ironic
rejects an unacknowledged or changed identity before insertion or boot. Power-on
and reboot requests are guarded as well; power-off is always available.
Publication names include the node and deployment UUIDs, and re-registration
must preserve both identifiers.

While at this publication barrier, the node API permits only the matching
identity acknowledgement and a ``ramdisk_media_cleanup=true`` update. Other
fields remain protected. Unhold explicitly schedules the next conductor deploy
step without waiting for an agent heartbeat. A repeated unhold can recover an
interruption before scheduling. Cancel a held deployment with ``abort`` so
teardown runs without executing the pending boot step. These exceptions do not
change the API or heartbeat behavior of other held deployments.

After database loss, the controller restores frozen boot/configuration inputs
and the persisted identity before adoption. For an already running guest,
Ironic verifies the mounted identities and republishes the same sources without
changing media, boot order or power. For a powered-off guest, it can complete a
partial insertion. If publication URLs cannot be reproduced, recovery fails
rather than replacing a running deployment's media.

For teardown, set ``instance_info.ramdisk_media_cleanup`` to ``true`` before
adoption. This recovers ownership without fetching sources or inserting media.
Only media matching the acknowledged publication fingerprints is ejected;
unknown slot state prevents release and unrelated media is preserved. Repeated
cleanup retains the ownership proof until normal Ironic cleanup clears the
instance information. The controller must independently confirm power-off and
media release before discarding its durable record.

This protocol requires matching controller and Ironic implementations. A
prototype deployment without an externally persisted identity cannot recover
lost ownership by treating occupied virtual media as its own.

Creating a ramdisk
------------------

A ramdisk can be created using the ``ironic-ramdisk-base`` element from
ironic-python-agent-builder_, e.g. with Debian:

.. code-block:: shell

    export ELEMENTS_PATH=/opt/stack/ironic-python-agent-builder/dib
    disk-image-create -o /output/ramdisk \
        debian-minimal ironic-ramdisk-base openssh-server dhcp-all-interfaces

You should consider using the following elements:

* openssh-server_ to install the SSH server since it's not provided by default
  by some minimal images.
* devuser_ or dynamic-login_ to provide SSH access.
* dhcp-all-interfaces_ or simple-init_ to configure networking.

The resulting files (``/output/ramdisk.kernel`` and
``/output/ramdisk.initramfs`` in this case) can then be used when `Booting a
ramdisk`_.

Booting a ramdisk
-----------------

Pass the kernel and ramdisk as normally, also providing the ramdisk as an image
source, for example,

.. code-block:: shell

    baremetal node set <NODE> \
        --instance-info kernel=http://path/to/ramdisk.kernel \
        --instance-info ramdisk=http://path/to/ramdisk.initramfs
    baremetal node deploy <NODE>

Booting an ISO
--------------

The ``ramdisk`` deploy interface can also be used to boot an ISO image.
For example,

.. code-block:: shell

    baremetal node set <NODE> \
        --instance-info boot_iso=http://path/to/boot.iso
    baremetal node deploy <NODE>

.. note::

   While this interface example utilizes a HTTP URL, as with all fields
   referencing file artifacts in the ``instance_info`` field, a user is
   able to request a file path URL, or an HTTPS URL, or as a Glance Image
   Service object UUID.

.. warning::
   This feature, when utilized with the ``ipxe`` ``boot_interface``,
   will only allow a kernel and ramdisk to be booted from the
   supplied ISO file. Any additional contents, such as additional
   ramdisk contents or installer package files will be unavailable
   after the boot of the Operating System. Operators wishing to leverage
   this functionality for actions such as OS installation should explore
   use of the standard ``ramdisk`` ``deploy_interface`` along with the
   ``instance_info/kernel_append_params`` setting to pass arbitrary
   settings such as a mirror URL for the initial ramdisk to load data from.
   This is a limitation of iPXE and the overall boot process of the
   operating system where memory allocated by iPXE is released.

When choosing your boot ISO, your ISO image will need to be sufficient to boot
the hardware under normal conditions. For example, if the ISO is only
compatible with BIOS booting, then a host in UEFI mode will not boot.
This is not a limitation of Ironic, but an architectural limitation.

By default the Bare Metal service will cache the ISO locally and serve from its
HTTP server. If you want to avoid that, set the following:

.. code-block:: shell

    baremetal node set <NODE> \
        --instance-info ramdisk_image_download_source=http

ISO images are also cached across deployments, similarly to how it is done for
normal instance images. The URL together with the last modified response header
are used to determine if an image needs updating.

Using with Nova (Glance images)
-------------------------------

When deploying ramdisk nodes through Nova, the user creates a Glance image with
``kernel_id`` and ``ramdisk_id`` properties — the same AMI-style pattern used
for partition images. Nova sets ``image_source`` in the node's ``instance_info``
and Ironic resolves the kernel and ramdisk from Glance automatically.

#. Upload the kernel to Glance:

   .. code-block:: shell

      openstack image create my-ramdisk-kernel --public \
        --disk-format raw --container-format bare \
        --file my-ramdisk.kernel

   Store the image UUID as ``MY_KERNEL_UUID``.

#. Upload the ramdisk (initramfs) to Glance:

   .. code-block:: shell

      openstack image create my-ramdisk-initrd --public \
        --disk-format raw --container-format bare \
        --file my-ramdisk.initramfs

   Store the image UUID as ``MY_RAMDISK_UUID``.

#. Create the Glance image with ``kernel_id`` and ``ramdisk_id`` properties.
   Since the ramdisk deploy interface does not write to disk, the disk image
   file is not used — an empty placeholder file is sufficient.

   Include ``ironic_ramdisk_deploy=True`` so that the deploy interface
   autodetect mechanism can distinguish this image from a partition image
   (which also carries ``kernel_id`` / ``ramdisk_id``):

   .. code-block:: shell

      touch /tmp/placeholder
      openstack image create my-ramdisk-image --public \
        --disk-format raw --container-format bare \
        --property kernel_id=$MY_KERNEL_UUID \
        --property ramdisk_id=$MY_RAMDISK_UUID \
        --property ironic_ramdisk_deploy=True \
        --file /tmp/placeholder

#. Boot a Nova instance using this image:

   .. code-block:: shell

      openstack server create --image my-ramdisk-image \
        --flavor my-baremetal-flavor my-ramdisk-instance

Alternative: Using a boot ISO in Glance
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Instead of separate kernel and ramdisk images, you can reference a single boot
ISO stored in Glance via the ``boot_iso_id`` property:

#. Upload the boot ISO to Glance:

   .. code-block:: shell

      openstack image create my-ramdisk-boot-iso --public \
        --disk-format iso --container-format bare \
        --file my-ramdisk.iso

   Store the image UUID as ``MY_BOOT_ISO_UUID``.

#. Create the Glance image with the ``boot_iso_id`` property:

   .. code-block:: shell

      touch /tmp/placeholder
      openstack image create my-ramdisk-image --public \
        --disk-format raw --container-format bare \
        --property boot_iso_id=$MY_BOOT_ISO_UUID \
        --property ironic_ramdisk_deploy=True \
        --file /tmp/placeholder

#. Boot a Nova instance as above:

   .. code-block:: shell

      openstack server create --image my-ramdisk-image \
        --flavor my-baremetal-flavor my-ramdisk-instance

.. note::
   The disk image file attached to the Glance image is **not** used by the
   ramdisk deploy interface. Only the kernel and ramdisk referenced by
   ``kernel_id`` / ``ramdisk_id``, or the ISO referenced by ``boot_iso_id``,
   are booted.

Limitations
-----------

The intended use case is for advanced scientific and ephemeral workloads
where the step of writing an image to the local storage is not required
or desired. As such, this interface does come with several caveats:

* Configuration drives are not supported with network boot, only with Redfish
  virtual media.
* Disk image contents are not written to the bare metal node.
* Users and Operators who intend to leverage this interface should
  expect to leverage a metadata service, custom ramdisk images, or the
  ``instance_info/ramdisk_kernel_arguments`` parameter to add options to
  the kernel boot command line.
* When using PXE/iPXE boot, bare metal nodes must continue to have network
  access to PXE and iPXE network resources. This is contrary to most tenant
  networking enabled configurations where this access is restricted to
  the provisioning and cleaning networks
* As with all deployment interfaces, automatic cleaning of the node will
  still occur with the contents of any local storage being wiped between
  deployments.

Common options
--------------

Disable persistent boot device for ramdisk iso boot
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For iso boot, Ironic sets the boot target to continuously boot from
the iso attached over virtual media. This behaviour may not always be
desired e.g. if the vmedia is installing to hard drive and then
rebooting. In order to instead set the virtual media to be one time
boot Ironic provides the ``force_persistent_boot_device`` flag in the
node's ``driver_info``. Which can be set to ``Never``::

    $ openstack baremetal node set --driver-info force_persistent_boot_device='Never' <node>

.. _ironic-python-agent-builder: https://opendev.org/openstack/ironic-python-agent-builder
.. _openssh-server: https://docs.openstack.org/diskimage-builder/latest/elements/openssh-server/README.html
.. _devuser: https://docs.openstack.org/diskimage-builder/latest/elements/devuser/README.html
.. _dynamic-login: https://docs.openstack.org/diskimage-builder/latest/elements/dynamic-login/README.html
.. _dhcp-all-interfaces: https://docs.openstack.org/diskimage-builder/latest/elements/dhcp-all-interfaces/README.html
.. _simple-init: https://docs.openstack.org/diskimage-builder/latest/elements/simple-init/README.html
