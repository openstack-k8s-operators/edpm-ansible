Name: edpm-molecule-prebuilt-driver
Version: 1.0
Release: 1
Summary: Inert accelerator artifact for Molecule validation
License: Apache-2.0
BuildArch: noarch

%description
Supply an inert module-shaped file for role provenance and initramfs checks.

%install
mkdir -p %{buildroot}/usr/lib/modules/%{kernel_release}/extra
printf 'inert module payload\n' > %{buildroot}/usr/lib/modules/%{kernel_release}/extra/nvidia.ko

%files
/usr/lib/modules/%{kernel_release}/extra/nvidia.ko
