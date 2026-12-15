=============================
Playbook - configure_ovs_dpdk
=============================

.. note::
    List ``configure-ovs-dpdk`` before ``configure-network``: the DPDK
    ``other_config`` must be set before ``os-net-config`` creates the bridges.

.. literalinclude:: ../../../playbooks/configure_ovs_dpdk.yml
   :language: YAML
