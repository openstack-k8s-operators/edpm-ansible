=========================
Role - edpm_accel_drivers
=========================

Select the driver supply
========================

Add ``accel-drivers`` to the NodeSet ``spec.services`` list and enable at least
one vendor. Omit the service when you need no accelerator management. Retire
any existing injector separately before removing the service.

Choose ``driver_supply`` for all enabled vendors:

* Use ``package`` to install drivers on mutable hosts.
* Use ``image`` to validate drivers in a bootc OS image.
* Use ``container-injected`` to load drivers from containers on either host
  type.

Configure each vendor separately. For example, inject NVIDIA and AMD drivers:

.. code-block:: yaml

   edpm_accel_drivers:
     driver_supply: container-injected
     bootc:
       expected_kernel: "<release kernel>"
     vendors:
       nvidia_gpu:
         enabled: true
         module: nvidia
         expected_driver_version: "<NVIDIA driver version>"
         denylist_modules: [nouveau]
         injector:
           image: "registry.example.com/drivers/nvidia@sha256:<64 hex digits>"
       amd_gpu:
         enabled: true
         module: amdgpu
         expected_driver_version: "<AMD driver version>"
         denylist_modules: []
         injector:
           image: "registry.example.com/drivers/amd@sha256:<64 hex digits>"

Prepare the host and configuration
----------------------------------

* Set each vendor's ``module`` to its actual image supplied host driver.
  Keep NVIDIA's ``nouveau`` denylist entry. Add ``nvidia`` to denylist only
  if your GPU device passthrough scenario doesn't need Fabric Manager. Clear AMD's
  default ``amdgpu`` denylist when you need that module (e.g. in vGPU scenario).
* On bootc, set ``bootc.expected_kernel``, ``bootc.expected_image`` and each
  vendor's ``expected_driver_version`` to check existing artifacts.
* Keep ``bootc.strict: true`` and pin injector images by digest. Use
  ``strict: false`` only for development tags.
* Reserve repository, custom-URL and kernel-pinning settings for ``package``
  driver supply. Choose either a repository or a custom URL, and specify a kernel
  version when enabling pinning.
* Use OS with Podman 5.4+, Quadlet and cgroup v2 for container supply. Keep competing
  driver modules out of the host OS and initramfs. Supply any firmware that the
  GPU requires through the host's firmware provisioning procedure.
* Give every injector a distinct ``unit_name`` and primary module. Keep the
  default names unless you need different names.
* Configure optional ``volumes`` as read-only mounts at the image's
  declared ``mount_targets``. No mounts are normally needed.
* Use ``injector.before`` for ordering; keep the defaults where appropriate.
* Enable ``features.nvidia_mig.manage`` only for the NVIDIA MIG/SR-IOV workflow,
  including VF creation. Shorten or empty the geometry list to remove owned
  configuration; set ``manage: false`` to leave it untouched.

Supply a compatible driver container
-------------------------------------

Satisfy this image contract for each injector:

* Package prebuilt modules for the target kernel and include ``modinfo`` and
  ``modprobe``. Match the first whitespace-separated vermagic token to the
  target host's ``uname -r``. Include module version and signature metadata.
* Add the JSON label ``io.openstack.edpm.accel-drivers`` with ``version: 1``.
  Set its ``module`` to the same name as ``vendors.<vendor>.module``.
* Set ``module_root`` to the container-local inspection root. Place the module
  tree and its ``depmod`` index under ``<module_root>/lib/modules/<kernel>``;
  use ``/`` for a normal container filesystem.
* Provide a long-running native entrypoint that loads the driver and starts
  any required vendor daemons. Include Fabric Manager only for profiles that
  require it, and verify those daemons in your readiness probe.
* Set ``readiness`` to an absolute executable and its arguments, as a JSON
  array. Return zero only after the module and required daemons become ready.
* List additional loader-required modules in ``required_modules``. Declare
  optional read-only configuration mount destinations in ``mount_targets``;
  keep the loader and module tree outside those destinations.
* Supply compatible user-space tools in the container, or provide compatible
  host tools as a fallback. Include ``nvidia-smi`` for NVIDIA checks. For other
  vendors, also provide a source-local ``userspace_check`` command array that
  verifies compatibility with the loaded driver.
* Publish the image and configure its registry digest in ``injector.image``.
  Qualify the image, kernel and hardware combination before production use.

Build a minimal NVIDIA driver container
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use this example for a standalone PCIe NVIDIA compute GPU that supports the
OpenRM driver, without Fabric Manager, vGPU or MIG/SR-IOV management. Adapt the
loader and probes to your vendor's requirements before using another profile.

Prepare a RHEL 10.1+ build environment with Podman and access to the required
Red Hat repositories, including AppStream, Extensions and Supplementary.
Choose a digest-pinned RHEL bootc base with the target host's architecture and
kernel. Provide build-time repository credentials through your build system;
keep them out of the Containerfile and final image.

Use ``rhel-drivers install --force nvidia`` on a GPU-less builder. Omit
``--force`` only when the builder passes the tool's hardware-compatibility
checks. Keep the kernel checks below even with ``--force``. Follow the
`Red Hat accelerator installation instructions
<https://access.redhat.com/solutions/7134876>`_ for repository prerequisites.

Create these four files in an empty build directory.

1. Create ``Containerfile``:

   .. code-block:: dockerfile

      ARG BASE_IMAGE
      FROM ${BASE_IMAGE}
      ARG KERNEL_RELEASE
      RUN test -n "${KERNEL_RELEASE}" && \
          test -d "/usr/lib/modules/${KERNEL_RELEASE}" && \
          dnf install -y rhel-drivers kmod && \
          rhel-drivers install --force nvidia && \
          dnf clean all
      COPY check-build driver-ready activate-driver /usr/local/bin/
      RUN chmod 0755 /usr/local/bin/check-build \
          /usr/local/bin/driver-ready /usr/local/bin/activate-driver && \
          /usr/local/bin/check-build "${KERNEL_RELEASE}"
      LABEL io.openstack.edpm.accel-drivers='{"version":1,\
      "module":"nvidia","module_root":"/",\
      "required_modules":["nvidia_uvm"],\
      "readiness":["/usr/local/bin/driver-ready"]}'
      ENTRYPOINT ["/usr/local/bin/activate-driver"]

2. Create ``check-build`` to check artifacts without loading them. Pass the
   target kernel explicitly; reserve ``uname -r`` for runtime checks:

   .. code-block:: bash

      #!/bin/bash
      set -euo pipefail
      kernel_release=${1:?Supply the target kernel release}
      depmod -a "$kernel_release"
      for module in nvidia nvidia_uvm; do
          read -r module_release build_flags <<< \
              "$(modinfo -k "$kernel_release" -F vermagic "$module")"
          test "$module_release" = "$kernel_release"
          test -n "$(modinfo -k "$kernel_release" -F sig_key "$module")"
      done
      driver_version=$(modinfo -k "$kernel_release" -F version nvidia)
      test -n "$driver_version"
      command -v nvidia-smi
      printf '%s\n' "$kernel_release" > /etc/driver-kernel
      printf '%s\n' "$driver_version" > /etc/driver-version

3. Create ``driver-ready`` to verify the live driver and user space:

   .. code-block:: bash

      #!/bin/bash
      set -euo pipefail
      test "$(uname -r)" = "$(cat /etc/driver-kernel)"
      test -d /sys/module/nvidia_uvm
      driver_version=$(cat /etc/driver-version)
      test "$(cat /sys/module/nvidia/version)" = "$driver_version"
      gpu_versions=$(nvidia-smi --query-gpu=driver_version \
          --format=csv,noheader)
      test -n "$gpu_versions"
      while IFS= read -r gpu_version; do
          test "$gpu_version" = "$driver_version"
      done <<< "$gpu_versions"

4. Create ``activate-driver`` as the activation entrypoint. Keep the container
   running after loading the modules; leave module removal out of its shutdown
   path:

   .. code-block:: bash

      #!/bin/bash
      set -euo pipefail
      test "$(uname -r)" = "$(cat /etc/driver-kernel)"
      modprobe nvidia
      modprobe nvidia_uvm
      /usr/local/bin/driver-ready
      exec sleep infinity

Replace the placeholders, build the image and inspect its artifacts without
running its activation entrypoint:

.. code-block:: bash

   BASE_IMAGE='registry.redhat.io/rhel10/rhel-bootc@sha256:<base digest>'
   KERNEL_RELEASE='<target host kernel release>'
   DRIVER_IMAGE='registry.example.com/drivers/nvidia:example'
   sudo podman build --build-arg BASE_IMAGE="$BASE_IMAGE" \
       --build-arg KERNEL_RELEASE="$KERNEL_RELEASE" -t "$DRIVER_IMAGE" .
   sudo podman run --rm --network=none --entrypoint=modinfo \
       "$DRIVER_IMAGE" -k "$KERNEL_RELEASE" -F vermagic nvidia
   sudo podman push --digestfile=driver.digest "$DRIVER_IMAGE"

Use the registry digest from ``driver.digest`` in
``vendors.nvidia_gpu.injector.image``. Set ``module: nvidia``, retain
``denylist_modules: [nouveau]`` and leave ``features.nvidia_mig.manage: false``
for this example. Apply the corresponding host blacklist arguments and reboot
before deploying the injector. Test activation through the role on a disposable
GPU host with the matching kernel and firmware; complete a reboot and workload
check before production use.

For AMD, install the kernel driver with
``rhel-drivers install --force amdgpu`` and install ROCm separately with
``dnf install rocm rocm-devel``. Supply AMD-specific activation, readiness and
user-space probes, and update the label and vendor configuration accordingly.
For NVIDIA vGPU, obtain the entitled vGPU Manager host package from NVIDIA and
follow its installation procedure in place of the Red Hat driver-channel step.
Include its host module and matching runtime tools before checking the image.

Use drivers from the OS image
-----------------------------

Set ``driver_supply: image`` and select a bootc image containing the appropriate
datacenter, vendor-entitled vGPU Manager or AMD host driver. Install vGPU host
packages from the vendor's channel. Build and qualify the image before deploying
it to the NodeSet.

* Include a kernel-matched module with RPM ownership, version and signature
  metadata. Compare only the first vermagic token with the target kernel
  release; preserve trailing build flags.
* Verify signing-key trust separately from ``require_signed_module`` metadata
  checks.
* Keep any initramfs driver payload consistent with the on-disk module. Set
  ``require_initramfs_payload: true`` when you require that payload in early
  boot. Rebuild affected initramfs contents during the OS image build.
* Supply the driver artifact even when you intentionally denylist it for
  passthrough. For a driver-free host, select container supply or omit
  ``accel-drivers`` when you need no accelerator management.
* Reboot staged bootc deployments before validation. Apply kernel arguments
  through ``edpm_kernel`` and reboot to activate them.

Declare module policy
---------------------

List intentionally disabled modules in ``vendors.<vendor>.denylist_modules``.
For image supplies, configure matching host policy before deployment. For
package supply, review the blacklist and module-unload actions before applying
the denylist. Keep modules available whenever an injector or the MIG/SR-IOV
workflow requires them.

Use kernel arguments to avoid adding blacklist files to the OS image:

* Use ``module_blacklist=...`` to prevent insertion, including from privileged
  containers. Use canonical names such as ``nvidia_drm``.
* Use ``modprobe.blacklist=...`` to suppress automatic kmod loading; add a hard
  blacklist when you must also prevent explicit or dependency loading.
* Use ``rd.driver.blacklist=...`` for initramfs suppression, and provide
  complementary suppression after switch-root.

Alternatively, supply module configuration files that cover both boot stages.
For static GPU passthrough with an image-owned driver, keep host Fabric Manager
and MIG/SR-IOV initialization inactive and configure:

.. code-block:: yaml

   edpm_accel_drivers:
     driver_supply: image
     vendors:
       nvidia_gpu:
         enabled: true
         denylist_modules: [nouveau, nvidia]
     features:
       nvidia_mig:
         manage: false
   edpm_kernel_args: >-
     module_blacklist=nouveau,nvidia
     modprobe.blacklist=nouveau,nvidia
     rd.driver.blacklist=nouveau,nvidia

For the NVIDIA injector example, suppress only ``nouveau`` in all three
arguments and in ``denylist_modules``. Keep ``nvidia`` and ``nvidia_uvm`` loadable.

Merge these arguments with existing NodeSet arguments, apply them through
``edpm_kernel`` and reboot before validation. Skip OS-image and initramfs rebuilds
for kernel-argument-only changes. Align the booted policy with the selected
injector; fix conflicting arguments and reboot even when the injector matches
the kernel.

Configure IOMMU and VFIO device binding through the consumer's owner. Include
VFIO dependencies in the initramfs for early binding. Account for every host
device before applying a host-wide blacklist, and preserve drivers that host
fabric initialization requires.

Choose a GPU consumption mode
-----------------------------

Use this table to plan a deployment, rather than to establish product support.
Qualify hardware, firmware, host/guest drivers, hypervisor support and isolation
together. Check GPU fabric groups and PCI IOMMU groups separately, and verify
VM isolation independently of compute partitioning.

.. list-table:: Choose host drivers, passthrough and partitioning
   :header-rows: 1
   :widths: 23 29 32 16

   * - Mode
     - Configure the host driver
     - Configure fabric and isolation
     - Use the role
   * - vGPU, including vendor-supported SR-IOV VFs
     - Keep NVIDIA vGPU Manager or the applicable AMD GIM/PF driver available.
       Install matching guest drivers in each guest.
     - Use vendor-supported VF/vGPU mechanisms and profiles. Keep the PF under
       its host driver during VF creation.
     - Validate the driver supply. Enable NVIDIA runtime management explicitly;
       provision AMD GIM separately.
   * - Whole GPU device passthrough, without host fabric initialization
     - Denylist the host GPU driver and competing drivers. Supply image-owned
       artifacts or omit the role on a driver-free host.
     - Assign the device and required IOMMU group through VFIO. Keep host FM
       and driver-loading injectors inactive.
     - Validate suppression. Configure binding and VM assignment separately.
   * - Whole NVLink or xGMI group passthrough
     - Follow the platform's fabric design. Apply a static blacklist only when
       host driver and fabric management need no access to those modules.
     - Assign the vendor-approved GPU/fabric set and satisfy IOMMU constraints.
       Select switch ownership and FM placement for the chosen NVIDIA full
       passthrough or shared-NVSwitch mode.
     - Validate module policy. Qualify topology and group assignment separately.
   * - Isolated NVLink groups with NVIDIA Fabric Manager
     - Keep the selected FM/NVSwitch generation's required modules available.
       Preserve ``nvidia`` when the workflow requires host GPU initialization.
     - Activate the supported FM partition, then perform the prescribed
       per-device VFIO handover and teardown.
     - Supply required daemons with the image. Manage FM partitions separately.
   * - Isolated xGMI groups with AMD PSP/GIM
     - Preserve the required PF/management driver during isolation setup.
       Choose the denylist for the actual driver and platform.
     - Configure PSP/GIM sharing and topology-defined VF groups through the
       vendor workflow. Use one VF per PF for the referenced GIM XGMI procedure.
     - Validate module policy. Configure PSP and GIM separately.
   * - AMD Fabric Manager (AFM) rack-scale isolated groups
     - Follow the platform's management-stack requirements; select modules
       from that contract.
     - Configure AFM/AFOS and vPods through the rack-scale platform workflow.
       Qualify it separately from legacy xGMI/PSP arrangements.
     - Validate drivers and policy. Provision AFM/AFOS and vPods separately.
   * - NVIDIA MIG
     - Keep the host driver available for MIG setup and the selected
       consumption mechanism.
     - Use the supported vGPU/SR-IOV stack for VM exposure. Verify the GPU
       generation's capabilities before assigning MIG instances to guests.
     - Enable NVIDIA MIG/SR-IOV management explicitly. Assign resources through
       the consumer.
   * - AMD CPX compute partitioning
     - Keep the applicable management/driver stack available. Keep ``amdgpu``
       loadable for host ROCm workloads.
     - Configure compute and memory partitioning separately. Qualify VM
       exposure, SR-IOV/VF assignment and xGMI isolation independently.
     - Validate drivers and policy. Manage CPX and memory partitions separately.

Consult the vendor and upstream procedures for your platform:

* `NVIDIA Fabric Manager deployment and virtualization models
  <https://docs.nvidia.com/datacenter/tesla/fabric-manager-user-guide/index.html>`_.
* `NVIDIA MIG user guide
  <https://docs.nvidia.com/datacenter/tesla/mig-user-guide/index.html>`_.
* `AMD GIM XGMI framebuffer-sharing configuration
  <https://instinct.docs.amd.com/projects/virt-drv/en/latest/userguides/XGMI_configuration.html>`_.
* `AMD Instinct compute and memory partitioning
  <https://instinct.docs.amd.com/projects/virt-drv/en/latest/userguides/GPU_partitioning.html>`_.
* `AMD rack-scale fabric management and vPods
  <https://www.amd.com/en/blogs/2026/ai-networking-built-for-scale.html>`_.
* `Kernel module blacklist parameters
  <https://www.kernel.org/doc/html/latest/admin-guide/kernel-parameters.html>`_ and
  `dracut command-line options <https://dracut-ng.github.io/dracut.html>`_.

Update or recover a deployment
------------------------------

* Drain workloads before changing injector images, mounts or ordering. Use a
  maintenance reboot to change an image or module family while the old driver
  remains loaded, including changes that keep the same driver version.
* After a rejected bootc driver update, drain workloads and reboot with the
  affected old injector inhibited. Deploy the matching image with its module
  absent, then verify the driver and workloads before returning the node to
  service. Retire an old injector through its lifecycle owner before renaming
  it or switching supply.
* Correct vendor-specific failures and retry deployment for that vendor.
  Preserve healthy peers' running state and boot activation. Check all
  injectors after a shared kernel or OS validation failure.
* Correct MIG/SR-IOV configuration failures and retry without draining workloads
  or rebooting the node - next-boot inhibition does not apply for these.
* Correct each preflight failure before deploying additional injectors. Leave
  running workloads intact during failure recovery; schedule draining and
  maintenance reboots explicitly.
* For a no-enabled-vendor error, enable the intended vendor or omit
  ``accel-drivers`` from ``spec.services``. Leave injector boot activation
  unchanged for this configuration error.
* Retry validated deployments to restore role-owned boot activation. Review
  administrator restrictions separately. Check the original failure and any
  cleanup error; inspect host state after connectivity loss or interruption.

Verify the deployment
---------------------

Read the JSON report at ``bootc.report_path`` for the booted OS image, kernel,
module metadata, injector identities and module-policy evidence. Inspect each
injector's service journal for subsequent startup failures. For the default
NVIDIA unit, run:

.. code-block:: bash

   sudo systemctl status edpm_accel_driver_nvidia_gpu.service
   sudo journalctl -u edpm_accel_driver_nvidia_gpu.service -b

Verify post-reboot readiness, device binding and workload operation for your
chosen mode before returning a node to service. Establish hardware qualification,
signing-key trust and vendor support separately from role validation.

Consult the role parameters
----------------------------

.. include::
  ../collections/osp/edpm/edpm_accel_drivers_role.rst
