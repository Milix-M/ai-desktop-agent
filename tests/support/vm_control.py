class _FakeContainer:
    def __init__(self, name="vm-1", status="running", running=True, health="healthy"):
        self.name = name
        self.status = status
        self.attrs = {
            "Config": {"Labels": {"com.docker.compose.project": "ai-desktop-agent"}},
            "State": {"Running": running, "Health": {"Status": health}},
        }
        self.restarted = False

    def reload(self):
        pass

    def restart(self, timeout=30):
        self.restarted = True
        self.status = "restarting"
