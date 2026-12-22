=========================
Role - edpm_accel_drivers
=========================

Select the driver supply
========================

Add ``accel-drivers`` to the NodeSet's ``spec.services`` list and enable at least
one vendor. Omit the service when you need no accelerator management. Retire
any existing injector separately before removing the service.

Use ``container-injected`` by default on bootc and ``package`` on mutable hosts.
Select ``image`` explicitly for baked drivers. Supply an injector image for every
enabled vendor when you leave the bootc selector unset. Keep the OS and initramfs
free of competing vendor modules. Do not use a baked-driver OS with that default.

Choose ``driver_supply`` for all enabled vendors:

* Use ``package`` to install drivers on mutable hosts.
* Use ``image`` to validate drivers in a bootc OS image.
* Use ``container-injected`` to load drivers from containers on either host
  type.

Configure each vendor separately to match the image driver profile. For example
multi-vendor vGPU driver profile, inject NVIDIA and AMD drivers:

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

Choose a GPU consumption mode
-----------------------------

Use this table to plan a deployment of the ``edpm_accel_drivers`` role
(``accel-drivers`` data-plane service) and understand separation of
responsibilities.

.. list-table:: Choose host drivers, passthrough and partitioning
   :header-rows: 1
   :widths: 23 29 32 16

   * - Mode
     - Configure the host driver
     - Configure fabric and isolation
     - Use the role's data-plane service
   * - vGPU, including vendor-supported SR-IOV VFs
     - Keep NVIDIA vGPU Manager or the applicable AMD GIM/PF driver available.
       Install matching guest drivers in each guest.
     - Use vendor-supported VF/vGPU mechanisms and profiles. Keep the PF under
       its host driver during VF creation.
     - Validate the driver supply. Enable driver activation separately.
   * - Whole GPU device passthrough, without host fabric initialization
     - Denylist the host GPU driver and competing drivers. Omit the
       ``accel-drivers`` service for a NodeSet which hosts boot into a
       driver-free immutable OS image.
     - Keep host FM and driver-loading injectors inactive (IOMMU provides
       isolation).
     - Validate the modules suppression. Pre-bind vfio module via kernel
       arguments separately.
   * - Whole NVLink or xGMI group passthrough
     - Follow the platform's fabric design. Apply a static denylist only when
       host driver and fabric management need no access to those modules.
     - Assign the vendor-approved GPU/fabric set and satisfy IOMMU constraints.
     - Validate module policy.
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
     - Validate drivers and policy. Provision AFM/AFOS and vPods separately.
   * - NVIDIA MIG
     - Keep the host driver available for MIG setup and the selected
       consumption mechanism.
     - Use the supported vGPU/SR-IOV stack for VM exposure. Verify the GPU
       generation's capabilities before assigning MIG instances to guests.
     - Enable NVIDIA MIG/SR-IOV management explicitly. Assign resources through
       the consumer separately.
   * - AMD CPX compute partitioning
     - Keep the applicable management/driver stack available. Keep ``amdgpu``
       loadable for host ROCm workloads.
     - Configure compute and memory partitioning separately.
     - Validate drivers and policy. Manage CPX and memory partitions separately.

.. important::

   Validate your image, kernel and hardware combination before production use
   with RHOSO. The firmware, guest drivers, fabric topology, hypervisor support,
   multi-tenant isolation, device partitioning and group assignment validations are not covered
   by the ``edpm_accel_drivers`` role. Repeat the relevant checks when an artifact,
   kernel or hardware changes.

Prepare the host and configuration
----------------------------------

For existing compute nodes, first follow `Schedule maintenance`_.

* Set each vendor's ``module`` to its actual image supplied host driver profile.
  Keep NVIDIA's ``nouveau`` denylist entry. Add ``nvidia`` to denylist only
  if your GPU device passthrough profile doesn't use Fabric Manager. Clear AMD's
  default ``amdgpu`` denylist when you need that module (e.g. in vGPU scenario).
* On bootc, set ``bootc.expected_kernel``, ``bootc.expected_image`` and each
  vendor's ``expected_driver_version`` to check existing artifacts.
  Use the actual booted OS identity from ``bootc status --json`` for
  ``bootc.expected_image`` (do not rely on ``BMH `` or ``OpenStackVersion`` data).
* Keep ``bootc.strict: true`` and pin injector images by digest. Use
  ``strict: false`` only for development tags.
* Reserve repository, custom-URL and kernel-pinning settings for ``package``
  driver supply. Choose either a repository or a custom URL, and specify a kernel
  version when enabling pinning.
* Use OS with Podman 5.4+, Quadlet and cgroup v2 for container supply. Keep competing
  driver modules out of the host OS and initramfs. Supply any firmware that the
  GPU requires through the host's firmware provisioning procedure.
* Configure optional ``volumes`` as read-only mounts at the image's
  declared ``mount_targets``. No mounts are normally needed.
* Use ``injector.before`` for ordering; keep the defaults where appropriate.
* Enable ``features.nvidia_mig.manage`` only for the NVIDIA MIG/SR-IOV workflow,
  including VF creation. Shorten or empty the geometry list to remove owned
  configuration; set ``manage: false`` to leave it untouched.

Schedule maintenance
--------------------

Schedule a maintenance window for the target NodeSet before updating,
rerunning or retiring accelerator services on existing compute nodes. You can skip
this section for initial deployment/provisioning of the NodeSet.

Disable Nova compute services on the target nodes via OpenStack client pod.
Complete in-flight operations before running the data-plane deployment which includes
either ``cleanup`` or ``accel-drivers`` services.
Prevent physical hosts maintenance to not interfere with the deployment or cleanup steps.

Supply a compatible driver container
-------------------------------------

Satisfy this image contract for each injector:

* Package prebuilt module files (``.ko``, including compressed variants) for the
  target kernel inside the image, and include ``modinfo`` and ``modprobe``.
  Preserve the build-generated ``version`` and ``vermagic`` fields in those
  module files. Inspect them with ``modinfo -F version <module>`` and
  ``modinfo -F vermagic <module>`` inside the container; add
  ``-k <target-kernel>`` when inspecting on a builder. Match the first
  whitespace-separated vermagic token to the target host's ``uname -r``.
* Preserve each module file's attached signature when packaging signed modules.
  With the default ``bootc.require_signed_module: true``, supply modules for
  which ``modinfo -F sig_key <module>`` returns a nonempty signing-key identifier.
  Verify that the target kernel trusts the signing key during target validation.
  Keep private signing keys outside the image.
* Add the JSON label ``io.openstack.edpm.accel-drivers`` with ``version: 1``.
  Set its ``module`` to the same name as ``vendors.<vendor>.module``.
  Use this label's ``version`` for the contract schema version. Keep driver
  version, vermagic and signature metadata in the module files, rather than
  supplying them through image tags or additional fields in this label.
* Set ``module_root`` to the container-local inspection root. Place the module
  tree and its ``depmod`` index under ``<module_root>/lib/modules/<kernel>``;
  use ``/`` for a normal container filesystem.
* Provide a long-running native entrypoint that loads the driver and starts
  any required vendor daemons. Include Fabric Manager only for profiles that
  require it, and verify those daemons in your readiness probe.
* Make startup idempotent when matching modules already remain loaded. Leave
  modules loaded and devices bound when the container stops or restarts; avoid
  device resets and configuration changes in its shutdown path. Reestablish
  required daemons and readiness on every start.
* Set ``readiness`` to an absolute executable and its arguments, as a JSON
  array. Return zero only after the module and required daemons become ready
  (or after GPU control plane hand off ocurred from ``nvidia`` driver to VFIO).
* List additional loader-required modules in ``required_modules``. Declare
  optional read-only configuration mount destinations in ``mount_targets``;
  keep the loader and module tree outside those destinations.
* Supply compatible user-space tools in the container, or provide compatible
  host tools as a fallback. Include ``nvidia-smi`` for NVIDIA checks. For other
  vendors, also provide a source-local ``userspace_check`` command array that
  verifies compatibility with the loaded driver.
* For native AMD retirement checks, supply the compatible ``amdsmi``
  Python package with its runtime library in the injector, or provide
  them on the host for fallback inspection via ``edpm_bootstrap_packages_bootstrap``.
* Publish the image and configure its registry digest in ``injector.image``.

Build a minimal NVIDIA driver container
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use this example for a standalone PCIe NVIDIA compute GPU profile that supports the
OpenRM driver as a containerized injector.

Prepare a RHEL 10.2 or later build environment with Podman and access to the required
Red Hat repositories, including AppStream, Extensions and Supplementary.
Choose a digest-pinned RHEL bootc base with the target host's architecture and
kernel. Provide build-time repository credentials through your build system.

Use ``rhel-drivers install --force nvidia`` on a GPU-less builder. Omit
``--force`` only when the builder passes the tool's hardware-compatibility
checks.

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
   sudo podman run --rm --network=none --read-only --entrypoint=cat \
       "$DRIVER_IMAGE" /etc/driver-version
   sudo podman push --digestfile=driver.digest "$DRIVER_IMAGE"

Retain the build log, base-image digest, injector registry digest and driver
version

.. important::

   Notice the driver digest value for your later data-plane deployment steps.

For AMD, install the kernel driver with
``rhel-drivers install --force amdgpu`` and install ROCm separately with
``dnf install rocm rocm-devel``. Supply AMD-specific activation, readiness and
user-space probes, and update the label and vendor configuration accordingly.

For NVIDIA vGPU, obtain the entitled vGPU Manager host package from NVIDIA and
follow its installation procedure in place of the Red Hat driver-channel step.
Include its host module and matching runtime tools before checking the image.

Validate the injector image on a GPU host
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use a temporary host with the platform/GPU SKU, firmware and kernel that you
intend to use in production. Follow `Schedule maintenance`_ if the host already
serves workloads. Validate the example vGPU driver profile as follows:

1. Inspect the published image without running its activation entrypoint:

   .. code-block:: bash

      INJECTOR_REF='registry.example.com/drivers/nvidia@sha256:<digest>'
      KERNEL_RELEASE='<target kernel release>'
      sudo podman pull "$INJECTOR_REF"
      sudo podman image inspect "$INJECTOR_REF" > injector-image.json
      sudo podman run --rm --network=none --read-only --entrypoint=modinfo \
          "$INJECTOR_REF" -k "$KERNEL_RELEASE" -F vermagic nvidia

   Match the first vermagic token to ``KERNEL_RELEASE`` and inspect the contract
   label.

2. Provision a driver-free OS with that kernel through your existing workflow,
   or use an already provisioned host.

3. For the test NodeSet CR provide a minimal service list
   with at least ``bootstrap``, ``download-cache``, ``install-os``,
   ``configure-os``, ``run-os``, ``reboot-os`` and ``accel-drivers`` in it.

4. Run the test NodeSet deployment with these inventory variables:

   .. code-block:: yaml

      edpm_accel_drivers:
        driver_supply: container-injected
        bootc:
          strict: true
          expected_kernel: "<target kernel release>"
          expected_image: "<clean booted OS reference>@sha256:<OS digest>"
          require_initramfs_payload: false
        vendors:
          nvidia_gpu:
            enabled: true
            module: nvidia
            expected_driver_version: "<version from /etc/driver-version>"
            denylist_modules: [nouveau]
            injector:
              image: "registry.example.com/drivers/nvidia@sha256:<digest>"
        features:
          nvidia_mig:
            manage: false

5. Run these checks on the host:

   .. code-block:: bash

      set -euo pipefail
      KERNEL_RELEASE='<target kernel release>'
      DRIVER_VERSION='<version from /etc/driver-version>'
      test "$(uname -r)" = "$KERNEL_RELEASE"
      sudo systemctl is-active --quiet edpm_accel_driver_nvidia_gpu.service
      test "$(cat /sys/module/nvidia/version)" = "$DRIVER_VERSION"
      test -d /sys/module/nvidia_uvm
      sudo podman exec accel_driver_nvidia_gpu /usr/local/bin/driver-ready
      sudo podman exec accel_driver_nvidia_gpu nvidia-smi \
          --query-gpu=name,uuid,pci.bus_id,driver_version --format=csv
      sudo podman container inspect accel_driver_nvidia_gpu \
          > injector-container.json
      sudo journalctl -u edpm_accel_driver_nvidia_gpu.service -b --no-pager \
          > injector-boot.log

   Compare the running container's image ID with the published image's inspected
   ID. Use host sysfs and the live readiness probe to verify driver loading.
   Inspect module files inside the injector.

6. Run a representative vGPU workload and verify its expected results, device count
   and error logs. Rerun the role to refresh its report for the current boot, then
   follow `Record validation evidence`_.

Use drivers from the OS image
-----------------------------

Set ``driver_supply: image`` and use a bootc image with a driver profile matching your
GPU consumption model. Select from profiles such as a datacenter driver with Fabric
Manager or without it, vendor-entitled vGPU Manager or AMD host driver.

Maintain this build time OS image contract, and match the boot policy (kernel arguments)
and runtime validation expectations with its driver profile:

* Include a kernel-matched module with RPM ownership, version and signature
  metadata.
* Verify signing-key trust separately from ``boots.require_signed_module`` metadata
  checks.
* Keep initramfs driver payload consistent with the on-disk module. Set
  ``bootc.require_initramfs_payload: true`` when you require that payload in early
  boot. Rebuild affected initramfs contents during the OS image build.
* Supply the driver artifact even when you denylist it for passthrough (you may need it
  in scenarios involving Fabric Manager and fabric configuration tasks).
* Apply staged bootc deployments and kernel arguments configured for the NodeSet
  before starting validation with ``accel-drivers``.
* Provide driver-loading integration in the image, kernel arguments, a vendor-specific
  data-plane service or a combination of these. Whenever applicable, assign
  Fabric Manager configuration, activation, operation and readiness to a separate
  data-plane service. Always include required packages in the OS image.

Build a minimal bootc OS image with baked NVIDIA drivers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use the same standalone PCIe OpenRM compute profile as the injector example.
Start from your digest-pinned, EDPM-ready RHEL 10 bootc base, with the target
architecture, kernel, firmware and repository access. Keep the base image's boot
configuration and normal EDPM contents.

Create a separate build directory. Copy ``check-build`` from the injector example
into it. Keep the injector's ``activate-driver`` and container entrypoint out
of this OS-image build. Then create these two files.

1. Create ``Containerfile``:

   .. code-block:: dockerfile

      ARG BASE_IMAGE
      FROM ${BASE_IMAGE}
      ARG KERNEL_RELEASE
      RUN test -n "${KERNEL_RELEASE}" && \
          test -d "/usr/lib/modules/${KERNEL_RELEASE}" && \
          dnf install -y rhel-drivers kmod dracut && \
          rhel-drivers install --force nvidia && \
          dnf clean all
      COPY check-build check-os-build /usr/local/bin/
      RUN chmod 0755 /usr/local/bin/check-build \
          /usr/local/bin/check-os-build && \
          /usr/local/bin/check-os-build "${KERNEL_RELEASE}"

2. Create ``check-os-build``. Require one image kernel, verify module ownership,
   and rebuild its initramfs with an explicit kernel release:

   .. code-block:: bash

      #!/bin/bash
      set -euo pipefail
      kernel_release=${1:?Supply the image kernel release}
      set -- /usr/lib/modules/*
      test "$#" -eq 1
      test "${1##*/}" = "$kernel_release"
      /usr/local/bin/check-build "$kernel_release"
      for module in nvidia nvidia_uvm; do
          module_path=$(modinfo -k "$kernel_release" -n "$module")
          rpm -qf "$(readlink -f "$module_path")"
      done
      for package in dkms akmods; do
          if rpm -q "$package" >/dev/null 2>&1; then
              printf 'Remove unsupported build residue: %s\n' "$package" >&2
              exit 1
          fi
      done
      for modules_dir in /usr/lib/modules/*; do
          image_kernel=${modules_dir##*/}
          dracut --force --no-hostonly --add-drivers 'nvidia nvidia_uvm' \
              "$modules_dir/initramfs.img" "$image_kernel"
      done
      bootc container lint

Keep ``--force`` for GPU-less builders and retain the explicit kernel checks.
Include the module payload without adding a force-load or VFIO-binding.
For an FM-dependent profile, include its package with required dependencies.

Build and publish from this separate directory:

.. code-block:: bash

   BASE_IMAGE='registry.example.com/edpm/base@sha256:<base digest>'
   KERNEL_RELEASE='<kernel release in that base image>'
   OS_IMAGE='registry.example.com/edpm/nvidia-os:example'
   sudo podman build --build-arg BASE_IMAGE="$BASE_IMAGE" \
       --build-arg KERNEL_RELEASE="$KERNEL_RELEASE" -t "$OS_IMAGE" .
   sudo podman run --rm --network=none --read-only --entrypoint=cat \
       "$OS_IMAGE" /etc/driver-version
   sudo podman image inspect "$OS_IMAGE" > os-image.json
   sudo podman push --digestfile=os.digest "$OS_IMAGE"

Retain the build log, OS digest and module RPM identities. For vGPU or AMD,
substitute the vendor-appropriate package source, modules and user space
before validating that profile.

Validate the baked-driver OS image on a GPU host
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

1. Provision or update a disposable target-SKU host to the published OS digest
   through your existing workflow.

2. Configure driver loading and fabric-service activation through their separate
   data-plane services of your test NodeSet. Add ``reboot-os`` to activate the
   configuration before  validation with ``accel-drivers``.

3. Deploy the test NodeSet with these inventory variables. Require initramfs
   payload for this example because ``check-os-build`` explicitly includes the
   modules:

   .. code-block:: yaml

      edpm_accel_drivers:
        driver_supply: image
        bootc:
          expected_kernel: "<kernel release in the OS image>"
          expected_image: "registry.example.com/edpm/nvidia-os@sha256:<OS digest>"
          require_signed_module: true
          require_initramfs_payload: true
        vendors:
          nvidia_gpu:
            enabled: true
            module: nvidia
            expected_driver_version: "<version from /etc/driver-version>"
            denylist_modules: [nouveau]
        features:
          nvidia_mig:
            manage: false

   Require successful artifact, provenance, kernel, initramfs-consistency and
   boot-policy checks. Supply no injector image for this route.

4. After the maintenance reboot, check the booted image and the host-owned
   driver on the target host:

   .. code-block:: bash

      set -euo pipefail
      KERNEL_RELEASE='<kernel release in the OS image>'
      DRIVER_VERSION='<version from /etc/driver-version>'
      sudo bootc status --json > bootc-status.json
      test "$(uname -r)" = "$KERNEL_RELEASE"
      read -r module_release build_flags <<< \
          "$(modinfo -k "$KERNEL_RELEASE" -F vermagic nvidia)"
      test "$module_release" = "$KERNEL_RELEASE"
      module_path=$(modinfo -k "$KERNEL_RELEASE" -n nvidia)
      rpm -qf "$(readlink -f "$module_path")"
      test "$(cat /sys/module/nvidia/version)" = "$DRIVER_VERSION"
      test -d /sys/module/nvidia_uvm
      nvidia-smi --query-gpu=name,uuid,pci.bus_id,driver_version --format=csv

   Compare the GPU inventory and reported driver versions with the expected
   hardware and build record.

5. Run the representative GPU workload, verify its results and inspect kernel
   and service logs. Rerun the role for a current-boot report, then follow
   `Record validation evidence`_. For static PF passthrough, use the declared
   denylist and consumer-owned VFIO binding instead: verify driver suppression,
   device ownership and guest workload operation rather than host ``nvidia-smi``.

Record validation evidence
--------------------------

Archive evidence from each target after the post-reboot checks:

.. code-block:: bash

   mkdir -p validation
   uname -r > validation/kernel-release.txt
   sudo bootc status --json > validation/bootc-status.json
   sudo cat /var/lib/openstack/accel-drivers/bootc-report.json \
       > validation/accel-drivers-report.json
   sudo journalctl -k -b --no-pager > validation/kernel-boot.log

Include the following information for your validated case record:

* The OS digest and, for container-injection, each vendor's injector digest.
* Kernel and driver version, firmware and boot policy.
* Platform/GPU SKU, and the driver profile from the image's digest-bound manifest.
* The tested GPU consumption model.
* Obtain FM/fabric evidence from its separate service owner when applicable.
* The target host, test date and historical evidence records for this exact
  combination. Retain failed and incomplete results.

Store and version records for deployment troubleshooting and support diagnostics.
Treat neither a successful deployment nor this record as hardware certification,
support statement or a release sign-off. Obtain vendor support terms separately.

If a deployment failure reports disabled driver startup, complete the recovery
steps in `Update or recover a deployment`_ before returning the host to service.
Follow runtime safety and retirement checks independently of the evidence record.



Declare module policy
---------------------

List intentionally disabled modules in ``vendors.<vendor>.denylist_modules``.
Package mode ensures the matching host state. Image mode ensures the validation policy.
You should use kernel arguments to ensure the host state with bootc:

* Use ``module_denylist=...`` to prevent insertion even from privileged
  containers, or when you must also prevent dependency loading.
  Use canonical names such as ``nvidia_drm``.
* Use ``modprobe.denylist=...`` to suppress automatic kmod loading into the userspace.
* Use ``rd.driver.denylist=...`` for initramfs suppression.

For static GPU passthrough of an image-owned driver, assuming no fabric initialization
is required, configure the following:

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
     module_denylist=nouveau,nvidia
     modprobe.denylist=nouveau,nvidia
     rd.driver.denylist=nouveau,nvidia

Update or recover a deployment
------------------------------

Keep the target NodeSet in the maintenance window described in
`Schedule maintenance`_ throughout recovery.

* Drain workloads before changing injector images, mounts or ordering. Use a
  maintenance reboot to change an image or module family while the old driver
  remains loaded, including changes that keep the same driver version.
* Read the deployment error and correct the named image, kernel or module-policy
  problem. If it reports disabled startup (leaves the running injector in place),
  keep it so until you complete recovery. For a driver
  replacement, drain the node, reboot, and deploy the matching image before
  resuming workloads. Restore automatic startup by completing a successful
  deployment rather than manually enabling the service.
* Retain the image and module name values to reuse the loaded driver without
  retirement or a module-unload reboot requirement.
  Allow for interruption of injector-owned daemons during service restart.
* Follow `Retire an injector`_ before removing a vendor or switching away from
  container supply.
* Retry the affected vendor's deployment after correcting its inputs. Leave
  other vendors' injectors running. Check every injector after a shared kernel
  or OS failure, and drain all workloads before a node-wide reboot.
* Correct MIG/SR-IOV configuration or reporting errors and retry. Keep the
  injector running. Drain workloads if the GPU-in-use check requests it.
  Follow instructions in the reported deployment error message.
* For a no-enabled-vendor error, enable the intended vendor or omit
  ``accel-drivers`` from ``spec.services``. Retire existing injectors before
  removing the service.
* Inspect the service status and journal after an interrupted deployment.
  Resolve both the original deployment error and any reported cleanup error
  before retrying. Retain administrator-imposed service restrictions.

Retire an injector
------------------

Use this procedure before removing an injector, removing or replacing its
vendor, or switching away from container supply. Use a normal ``accel-drivers``
deployment for changes in the unit dependencies, validation policy or expectations.
Changing the NodeSet's services list alone does not remove a containerized driver injector.

1. Follow `Schedule maintenance`_ for every targeted compute node. Keep Nova
   scheduling disabled and prevent new guest/GPU operations throughout cleanup.
   Drain workloads, if a reboot was requested by deployment error message.
2. Add ``cleanup`` to the NodeSet's ``spec.services``. Keep every unrelated
   service in that list to avoid removing it during cleanup. Choose the scope:

   * To retire every injector, remove ``accel-drivers`` from ``spec.services``.
   * To retire one vendor's injector, retain ``accel-drivers`` and set
     ``edpm_cleanup_accel_injectors`` in the NodeSet's Ansible variables. Use the
     old vendor key. To retire the NVIDIA injector, use:

   .. code-block:: yaml

      edpm_cleanup_accel_injectors:
        - vendor: nvidia_gpu

3. Rerun cleanup-only deployment after each requested reboot of a target node,
   and require success before deploying a replacement. Successfull cleanup
   removes the retired injector's startup inhibitor automatically with its owned service.
4. Clear the temporary target list with
   ``edpm_cleanup_accel_injectors: []`` after successful verification. Remove the
   retired vendor from your desired accelerator configuration, or configure its
   replacement image. Retain ``accel-drivers`` only when you want
   at least one vendor enabled. Deploy a replacement and follow
   `Verify the deployment`_ before allowing new workloads on a target node.

Keep the injector container running until you complete the retirement procedure.
If the injector container has exited, provide required tools on the host.
Follow `Update or recover a deployment`_ for other deployment failures.

To resume and complete a failed retirement of an injector:

1. Migrate the VMs that use that injector profile in the NodeSet.
   Drain all host workloads. Resolve any reported injector
   startup-inhibition errors before proceeding (do not reboot yet).
2. Keep the inhibitor in place and the old injector stopped. Do not redeploy
   ``accel-drivers`` or manually modify inhibitor or local EDPM services registry files.
3. Retry ``reboot-os`` and ``cleanup`` deployment. Keep the retirement
   targets until cleanup removes the old injector and verifies retirement.
4. After cleanup succeeds, deploy ``accel-drivers`` to apply injector replacement.

Verify the deployment
---------------------

Verify post-reboot readiness, device binding, signing-key trust and workload
operation for your chosen mode before returning a node to service. Inspect each
injector's service status and journal.

Check the runtime report at ``/var/lib/openstack/accel-drivers/bootc-report.json`` 
(``bootc.report_path``) for the booted OS image, kernel, module metadata, injector
identities and module-policy evidence. 

Consult the role parameters
----------------------------

.. include::
  ../collections/osp/edpm/edpm_accel_drivers_role.rst
