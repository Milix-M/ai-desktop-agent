import os
import socket

from docker.errors import NotFound


class _FakeContainer:
    def __init__(self, name, status="running", labels=None, health=None):
        self.name = name
        self.id = name
        self.status = status
        self.attrs = {
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "ai-desktop-agent",
                    "ai-desktop-agent.project": "ai-desktop-agent",
                    **(labels or {}),
                }
            },
            "Image": "test-vm-image:latest",
            "State": {"Health": {"Status": health}} if health else {},
        }
        self.stopped = False
        self.removed = False
        self.restarted = False
        self.started = False

    def reload(self):
        pass

    def stop(self, timeout=10):
        self.stopped = True
        self.status = "exited"

    def start(self):
        self.started = True
        self.status = "running"

    def restart(self, timeout=30):
        self.restarted = True
        self.status = "running"

    def remove(self, force=False):
        self.removed = True
        registry = getattr(self, "_networks", None)
        if registry is not None:
            for network in registry.items.values():
                network.attrs["Containers"].pop(self.id, None)
        self.attrs.setdefault("NetworkSettings", {})["Networks"] = {}


class _FakeContainers:
    def __init__(self, client):
        self.client = client
        self.items: list[_FakeContainer] = []
        self.runs: list[dict] = []

    def list(self, all=True, filters=None, sparse=False):
        items = [c for c in self.items if not c.removed]
        container_id = (filters or {}).get("id")
        if container_id:
            if self.client.backend.id.startswith(container_id):
                items.append(self.client.backend)
            items = [c for c in items if c.id.startswith(container_id)]
        volume = (filters or {}).get("volume")
        if volume:
            items = [
                c for c in items if any(m.get("Name") == volume for m in c.attrs.get("Mounts", []))
            ]
        label = (filters or {}).get("label", "")
        if isinstance(label, str):
            label = [label] if label else []
        for expression in label:
            key, separator, value = expression.partition("=")
            items = [
                c
                for c in items
                if key in c.attrs["Config"]["Labels"]
                and (not separator or c.attrs["Config"]["Labels"][key] == value)
            ]
        return list(items)

    def get(self, name):
        for c in self.items:
            if c.name == name:
                return c
        if name == socket.gethostname():
            return self.client.backend
        raise NotFound(f"no such container: {name}")

    def run(self, image, **kwargs):
        self.runs.append({"image": image, **kwargs})
        if kwargs.get("remove"):
            return None
        c = _FakeContainer(
            name=kwargs.get("name", "new"),
            status="running",
            labels=kwargs.get("labels", {}),
        )
        self.items.append(c)
        c.attrs["Mounts"] = [
            {"Type": "volume", "Name": name, "Destination": config["bind"]}
            for name, config in kwargs.get("volumes", {}).items()
            if name in self.client.volumes.items
        ]
        if kwargs.get("network"):
            self.client.networks.get(kwargs["network"]).connect(c)
        return c


class _FakeNetwork:
    def __init__(self, collection, name, labels=None, driver="bridge", **kwargs):
        self.collection = collection
        self.name = self.id = name
        self.attrs = {
            "Labels": labels or {},
            "Driver": driver,
            "Containers": {},
            "IPAM": kwargs.get("ipam") or {"Config": [{"Subnet": "172.30.0.0/16"}]},
        }

    def reload(self):
        pass

    def connect(self, container, **kwargs):
        container._networks = self.collection
        self.attrs["Containers"][container.id] = {"Name": container.name}
        endpoints = container.attrs.setdefault("NetworkSettings", {}).setdefault("Networks", {})
        endpoints[self.name] = {
            "IPAddress": "172.30.0.2",
            "GwPriority": 0,
            "Aliases": kwargs.get("aliases"),
        }

    def disconnect(self, container):
        self.attrs["Containers"].pop(container.id, None)
        container.attrs.setdefault("NetworkSettings", {}).setdefault("Networks", {}).pop(
            self.name, None
        )

    def remove(self):
        assert not self.attrs["Containers"]
        self.collection.items.pop(self.name, None)


class _FakeNetworks:
    def __init__(self):
        self.items = {}

    def get(self, name):
        if name not in self.items:
            raise NotFound("no network")
        return self.items[name]

    def create(self, name, **kwargs):
        network = _FakeNetwork(self, name, **kwargs)
        self.items[name] = network
        return network


class _FakeDocker:
    def __init__(self):
        self.backend = _FakeContainer(socket.gethostname())
        self.networks = _FakeNetworks()
        self.containers = _FakeContainers(self)
        self.volumes = _FakeVolumes(self)
        project = os.environ.get("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
        management = self.networks.create(f"{project}_default")
        management.connect(self.backend)
        self.backend.attrs["NetworkSettings"]["Networks"][management.name]["GwPriority"] = 1

    def ping(self):
        return True


class _FakeVolume:
    def __init__(self, collection, name, driver="local", labels=None):
        self.collection = collection
        self.name = name
        self.attrs = {"Labels": labels or {}, "Driver": driver, "Options": None}

    def remove(self, force=False):
        if self.collection.client.containers.list(all=True, filters={"volume": self.name}):
            raise RuntimeError("volume in use")
        self.collection.items.pop(self.name)


class _FakeVolumes:
    def __init__(self, client):
        self.client = client
        self.items = {}

    def get(self, name):
        if name not in self.items:
            raise NotFound("no volume")
        return self.items[name]

    def create(self, name, **kwargs):
        volume = _FakeVolume(self, name, **kwargs)
        self.items[name] = volume
        return volume
