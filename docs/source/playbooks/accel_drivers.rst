===========================
Accelerator driver services
===========================

Add ``accel-drivers`` to the NodeSet ``spec.services`` list to run
``playbooks/accel_drivers.yml``. Enable at least one accelerator vendor and
choose the driver supply:

* Use the ``package`` default on mutable hosts, or explicitly select
  ``driver_supply: container-injected``.
* Supply a driver container for the ``container-injected`` default on bootc
  hosts, or select ``driver_supply: image`` for an OS image with driver modules.
* Omit ``accel-drivers`` when you need no accelerator management. Retire any
  existing injector separately before removing the service.

For ``image`` supply, include the kernel-matched driver and any required
initramfs payload during the OS image build. Apply kernel arguments through
``edpm_kernel`` and reboot before validation.

Supply optional image expectations for the booted OS,
using ``bootc status --json`` on the host.

Follow :doc:`../roles/role-edpm_accel_drivers` to configure vendors, build a
driver container, select a GPU consumption mode and verify the deployment.
