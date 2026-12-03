from unittest.mock import Mock

from ai_desktop_agent.server.vm_pool import VmInfo, VmInstance


def target_pool():
    pool = Mock()
    info = VmInfo("and-target", "saved Android", "running", kind="android", vnc_host="and-target")
    pool.list_vms.return_value = [info]
    pool.get_instance.return_value = VmInstance(info=info, container_id="stable-container")
    pool.instance_id.return_value = "stable-container"
    return pool
