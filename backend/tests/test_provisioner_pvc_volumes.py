"""Regression tests for provisioner three-way skills + PVC volume support."""

import pytest


def _thread_skill_mounts(
    provisioner_module,
    skills_container_path="/mnt/skills",
):
    return [
        provisioner_module.ExtraMount(
            host_path=f"/state/users/alice/threads/thread-1/skills_view/{category}",
            container_path=f"{skills_container_path}/{category}",
            read_only=True,
        )
        for category in ("public", "custom", "legacy", "integrations")
    ]


@pytest.mark.parametrize("volume_name", ["user-data", "shared-userdata"])
@pytest.mark.parametrize("broker", [False, True])
def test_pod_reuses_one_userdata_claim_for_all_subpaths(provisioner_module, broker, volume_name):
    """One PVC volume serves sandbox projections and broker-only credentials."""
    provisioner_module.USERDATA_VOLUME_NAME = volume_name
    provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
    provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
    provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
    provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:test"
    extra_mounts = [
        *_thread_skill_mounts(provisioner_module),
        *TestLarkCliBrokerSidecar._credential_mounts(provisioner_module),
    ]
    pod = provisioner_module._build_pod(
        "sandbox-1",
        "thread-1",
        user_id="alice",
        extra_mounts=extra_mounts,
        provision_lark_cli_broker=broker,
    )
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(pod)["spec"]
    claim_volumes = [volume for volume in spec["volumes"] if "persistentVolumeClaim" in volume]
    assert claim_volumes == [{"name": volume_name, "persistentVolumeClaim": {"claimName": "userdata-pvc"}}]
    declared_names = {volume["name"] for volume in spec["volumes"]}
    for container in [*spec["containers"], *spec.get("initContainers", [])]:
        assert all(mount["name"] in declared_names for mount in container.get("volumeMounts", []))

    sandbox_mounts = {mount["mountPath"]: mount for mount in spec["containers"][0]["volumeMounts"]}
    for category in ("public", "custom", "legacy", "integrations"):
        mount = sandbox_mounts[f"/mnt/skills/{category}"]
        assert mount["name"] == volume_name
        assert mount["subPath"] == f"deer-flow/users/alice/threads/thread-1/skills_view/{category}"
        assert mount["readOnly"] is True
    assert sandbox_mounts["/mnt/user-data"]["subPath"] == "deer-flow/users/alice/threads/thread-1/user-data"

    if broker:
        assert provisioner_module.LARK_CLI_CONFIG_CONTAINER_PATH not in sandbox_mounts
        container = next(item for item in spec["containers"] if item["name"] == "lark-cli-broker")
        mounts = {mount["mountPath"]: mount for mount in container["volumeMounts"]}
        for mount in mounts.values():
            assert mount["name"] == volume_name
        assert mounts[provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH]["subPath"] == "deer-flow/users/alice/integrations/lark-cli/config"
        assert mounts[provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH]["readOnly"] is True
        assert mounts[provisioner_module.LARK_BROKER_SIDECAR_LOCKS_PATH]["readOnly"] is False
        assert mounts[provisioner_module.LARK_BROKER_SIDECAR_DATA_PATH]["subPath"] == "deer-flow/users/alice/integrations/lark-cli/data"


@pytest.mark.parametrize("skills_claim", ["skills-pvc", "userdata-pvc"])
def test_unrestricted_pod_keeps_separate_skills_claim(provisioner_module, skills_claim):
    """Pin the documented exception when both settings point at one claim."""
    provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
    provisioner_module.SKILLS_PVC_NAME = skills_claim
    pod = provisioner_module._build_pod("sandbox-1", "thread-1", user_id="alice")
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(pod)["spec"]
    volumes = {volume["name"]: volume["persistentVolumeClaim"] for volume in spec["volumes"]}
    assert volumes == {
        "skills": {"claimName": skills_claim, "readOnly": True},
        "user-data": {"claimName": "userdata-pvc"},
    }
    mounts = {mount["mountPath"]: mount for mount in spec["containers"][0]["volumeMounts"]}
    assert mounts["/mnt/skills"]["name"] == "skills"
    assert mounts["/mnt/skills"]["readOnly"] is True
    assert mounts["/mnt/user-data"]["name"] == "user-data"


def test_hostpath_pod_keeps_broker_credential_volumes(provisioner_module):
    """HostPath broker credentials remain declared and isolated from sandbox."""
    provisioner_module.USERDATA_PVC_NAME = ""
    provisioner_module.SKILLS_PVC_NAME = ""
    provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
    provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:test"
    credentials = TestLarkCliBrokerSidecar._credential_mounts(provisioner_module)
    pod = provisioner_module._build_pod(
        "sandbox-1",
        "thread-1",
        user_id="alice",
        extra_mounts=credentials,
        provision_lark_cli_broker=True,
    )
    spec = provisioner_module.k8s_client.ApiClient().sanitize_for_serialization(pod)["spec"]
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    expected = {
        "lark-cli-config": ("/state/users/alice/integrations/lark-cli/config", "Directory"),
        "lark-cli-locks": ("/state/users/alice/integrations/lark-cli/config/locks", "DirectoryOrCreate"),
        "lark-cli-data": ("/state/users/alice/integrations/lark-cli/data", "DirectoryOrCreate"),
    }
    for name, (path, directory_type) in expected.items():
        assert volumes[name]["hostPath"] == {"path": path, "type": directory_type}
    assert not any("persistentVolumeClaim" in volume for volume in volumes.values())
    for container in [*spec["containers"], *spec.get("initContainers", [])]:
        assert all(mount["name"] in volumes for mount in container.get("volumeMounts", []))
    sandbox = spec["containers"][0]
    assert not any(mount["name"] in expected for mount in sandbox["volumeMounts"])
    broker = next(container for container in spec["containers"] if container["name"] == "lark-cli-broker")
    mounts = {mount["name"]: mount for mount in broker["volumeMounts"]}
    assert set(mounts) == set(expected)
    assert mounts["lark-cli-config"]["readOnly"] is True
    assert mounts["lark-cli-locks"]["readOnly"] is False
    assert mounts["lark-cli-data"]["readOnly"] is False
    assert all("subPath" not in mount for mount in mounts.values())


# ── _build_volumes ─────────────────────────────────────────────────────


class TestBuildVolumes:
    """Tests for _build_volumes: hostPath three-way vs PVC fallback."""

    # ── hostPath mode (default) ────────────────────────────────────────

    def test_hostpath_uses_three_projection_volumes(self, provisioner_module):
        """hostPath mode always mounts stable public/custom/legacy views."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1")
        assert len(volumes) == 4

    def test_hostpath_skills_public_volume(self, provisioner_module):
        """First skills volume mounts public/ subdirectory."""
        provisioner_module.SKILLS_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1")
        pub = volumes[0]
        assert pub.name == "skills-public"
        assert pub.host_path is not None
        assert pub.host_path.path == "/.deer-flow/skills_view/public"
        assert pub.host_path.type == "Directory"
        assert pub.persistent_volume_claim is None

    def test_hostpath_skills_custom_volume(self, provisioner_module):
        """Second skills volume mounts per-user custom directory."""
        provisioner_module.SKILLS_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1", user_id="user-7")
        custom = volumes[1]
        assert custom.name == "skills-custom"
        assert custom.host_path is not None
        assert custom.host_path.path == "/.deer-flow/users/user-7/skills_view/custom"
        assert custom.host_path.type == "Directory"

    def test_hostpath_skills_legacy_volume(self, provisioner_module):
        """Legacy projection is per-user and stable regardless of visibility."""
        provisioner_module.SKILLS_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1")
        legacy = volumes[2]
        assert legacy.name == "skills-legacy"
        assert legacy.host_path is not None
        assert legacy.host_path.path == "/.deer-flow/users/default/skills_view/legacy"
        assert legacy.host_path.type == "Directory"

    def test_hostpath_skills_projection_volumes_are_stable(self, provisioner_module):
        """Visibility changes update contents without recreating the Pod."""
        provisioner_module.SKILLS_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1")
        assert [volume.name for volume in volumes] == [
            "skills-public",
            "skills-custom",
            "skills-legacy",
            "user-data",
        ]

    def test_hostpath_userdata_includes_thread_id(self, provisioner_module):
        """hostPath user-data path should include thread_id."""
        provisioner_module.USERDATA_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("my-thread-42")
        userdata_vol = volumes[-1]
        path = userdata_vol.host_path.path
        assert path == "/.deer-flow/threads/my-thread-42/user-data"
        assert userdata_vol.host_path.type == "DirectoryOrCreate"

    # ── PVC mode (single-volume fallback) ──────────────────────────────

    def test_pvc_returns_two_volumes(self, provisioner_module):
        """PVC mode falls back to 1 skills volume + 1 user-data volume."""
        provisioner_module.SKILLS_PVC_NAME = "my-skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = ""
        volumes = provisioner_module._build_volumes("thread-1")
        assert len(volumes) == 2

    def test_skills_pvc_overrides_hostpath(self, provisioner_module):
        """When SKILLS_PVC_NAME is set, skills volume should use PVC."""
        provisioner_module.SKILLS_PVC_NAME = "my-skills-pvc"
        volumes = provisioner_module._build_volumes("thread-1")
        skills_vol = volumes[0]
        assert skills_vol.persistent_volume_claim is not None
        assert skills_vol.persistent_volume_claim.claim_name == "my-skills-pvc"
        assert skills_vol.persistent_volume_claim.read_only is True
        assert skills_vol.host_path is None

    def test_userdata_pvc_overrides_hostpath(self, provisioner_module):
        """When USERDATA_PVC_NAME is set, user-data volume should use PVC."""
        provisioner_module.USERDATA_PVC_NAME = "my-userdata-pvc"
        volumes = provisioner_module._build_volumes("thread-1")
        userdata_vol = volumes[-1]
        assert userdata_vol.persistent_volume_claim is not None
        assert userdata_vol.persistent_volume_claim.claim_name == "my-userdata-pvc"
        assert userdata_vol.host_path is None

    def test_both_pvc_set(self, provisioner_module):
        """When both PVC names are set, both volumes use PVC."""
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        volumes = provisioner_module._build_volumes("thread-1")
        assert volumes[0].persistent_volume_claim is not None
        assert volumes[-1].persistent_volume_claim is not None

    def test_pvc_volume_names_are_stable(self, provisioner_module):
        """PVC mode volume names must stay 'skills' and 'user-data'."""
        provisioner_module.SKILLS_PVC_NAME = "x"
        volumes = provisioner_module._build_volumes("thread-1")
        assert volumes[0].name == "skills"
        assert volumes[-1].name == "user-data"

    def test_extra_mount_uses_hostpath_when_userdata_pvc_is_disabled(self, provisioner_module):
        """Controlled extra mounts should become extra hostPath volumes by default."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            )
        ]

        volumes = provisioner_module._build_volumes("thread-1", extra_mounts=extra_mounts)

        # Three skill projections + user-data (4 base) + 1 extra volume.
        assert len(volumes) == 5
        extra_vol = volumes[-1]
        assert extra_vol.name == "extra-0"
        assert extra_vol.host_path.path == "/state/users/alice/integrations/lark-cli/config"
        assert extra_vol.host_path.type == "DirectoryOrCreate"

    def test_extra_mount_uses_userdata_pvc_when_configured(self, provisioner_module):
        """PVC mode should use the same DeerFlow data PVC for runtime config mounts."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            )
        ]

        volumes = provisioner_module._build_volumes("thread-1", extra_mounts=extra_mounts)

        # Three hostPath skill projections + one shared user-data PVC.
        assert len(volumes) == 4
        userdata_vol = next(volume for volume in volumes if volume.name == "user-data")
        assert userdata_vol.persistent_volume_claim.claim_name == "userdata-pvc"
        assert userdata_vol.host_path is None
        assert not any(volume.name.startswith("extra-") for volume in volumes)

    def test_extra_mount_rejects_paths_outside_deerflow_state(self, provisioner_module):
        """Provisioner must not accept arbitrary hostPath mounts from clients."""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/etc",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            )
        ]

        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module._build_volumes("thread-1", extra_mounts=extra_mounts)

        assert exc_info.value.status_code == 400

    def test_thread_skill_mounts_replace_hostpath_skill_volumes(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"

        volumes = provisioner_module._build_volumes(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(provisioner_module),
        )

        names = {volume.name for volume in volumes}
        assert not {"skills-public", "skills-custom", "skills-legacy"} & names
        assert names == {"user-data", "extra-0", "extra-1", "extra-2", "extra-3"}

    def test_custom_root_thread_mounts_replace_hostpath_skill_volumes(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        skills_root = "/custom-skills"

        volumes = provisioner_module._build_volumes(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(
                provisioner_module,
                skills_root,
            ),
            skills_container_path=skills_root,
        )

        names = {volume.name for volume in volumes}
        assert not {"skills-public", "skills-custom", "skills-legacy"} & names
        assert names == {
            "user-data",
            "extra-0",
            "extra-1",
            "extra-2",
            "extra-3",
        }

    def test_thread_skill_mounts_replace_skills_pvc_with_userdata_pvc_categories(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"

        volumes = provisioner_module._build_volumes(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(provisioner_module),
        )

        assert all(volume.name != "skills" for volume in volumes)
        extra_volumes = [volume for volume in volumes if volume.name.startswith("extra-")]
        assert extra_volumes == []
        assert [volume.name for volume in volumes] == ["user-data"]


# ── _build_volume_mounts ───────────────────────────────────────────────


class TestBuildVolumeMounts:
    """Tests for _build_volume_mounts: three-way mount paths and subPath."""

    # ── hostPath mode ──────────────────────────────────────────────────

    def test_hostpath_uses_three_projection_mounts(self, provisioner_module):
        """hostPath mode always mounts stable public/custom/legacy views."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert len(mounts) == 4

    def test_hostpath_skills_public_mount(self, provisioner_module):
        """Public skills mount at /mnt/skills/public, read-only."""
        provisioner_module.SKILLS_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert mounts[0].name == "skills-public"
        assert mounts[0].mount_path == "/mnt/skills/public"
        assert mounts[0].read_only is True

    def test_hostpath_skills_custom_mount(self, provisioner_module):
        """Per-user custom skills mount at /mnt/skills/custom, read-only."""
        provisioner_module.SKILLS_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert mounts[1].name == "skills-custom"
        assert mounts[1].mount_path == "/mnt/skills/custom"
        assert mounts[1].read_only is True

    def test_hostpath_skills_legacy_mount(self, provisioner_module):
        """Legacy skills mount at /mnt/skills/legacy, read-only."""
        provisioner_module.SKILLS_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert mounts[2].name == "skills-legacy"
        assert mounts[2].mount_path == "/mnt/skills/legacy"
        assert mounts[2].read_only is True

    def test_hostpath_skills_projection_mounts_are_stable(self, provisioner_module):
        """Hidden legacy content is represented by an empty mounted view."""
        provisioner_module.SKILLS_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert [mount.name for mount in mounts] == [
            "skills-public",
            "skills-custom",
            "skills-legacy",
            "user-data",
        ]

    def test_hostpath_userdata_read_write(self, provisioner_module):
        """User-data mount should always be read-write."""
        provisioner_module.SKILLS_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        userdata = mounts[-1]
        assert userdata.name == "user-data"
        assert userdata.mount_path == "/mnt/user-data"
        assert userdata.read_only is False

    # ── PVC mode ───────────────────────────────────────────────────────

    def test_pvc_returns_two_mounts(self, provisioner_module):
        """PVC mode falls back to 1 skills mount + 1 user-data mount."""
        provisioner_module.SKILLS_PVC_NAME = "x"
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert len(mounts) == 2

    def test_pvc_skills_mount_is_single_root(self, provisioner_module):
        """PVC mode skills mount is at /mnt/skills."""
        provisioner_module.SKILLS_PVC_NAME = "x"
        mounts = provisioner_module._build_volume_mounts("thread-1")
        assert mounts[0].mount_path == "/mnt/skills"

    def test_pvc_no_subpath_on_userdata(self, provisioner_module):
        """hostPath mode should not set sub_path on user-data mount."""
        provisioner_module.USERDATA_PVC_NAME = ""
        mounts = provisioner_module._build_volume_mounts("thread-1")
        userdata_mount = mounts[-1]
        assert userdata_mount.sub_path is None

    def test_skills_pvc_does_not_set_subpath_by_default(self, provisioner_module):
        """PVC-backed skills keep legacy root mount unless explicitly configured."""
        provisioner_module.SKILLS_PVC_NAME = "my-skills-pvc"
        provisioner_module.SKILLS_PVC_SUBPATH_TEMPLATE = ""
        mounts = provisioner_module._build_volume_mounts("thread-42", user_id="user-7")
        skills_mount = mounts[0]
        assert skills_mount.sub_path is None

    def test_skills_pvc_can_use_user_scoped_subpath_template(self, provisioner_module):
        """Operators can opt into per-user/thread skills subPath for shared PVCs."""
        provisioner_module.SKILLS_PVC_NAME = "my-skills-pvc"
        provisioner_module.SKILLS_PVC_SUBPATH_TEMPLATE = "deer-flow/users/{user_id}/threads/{thread_id}/skills"
        mounts = provisioner_module._build_volume_mounts("thread-42", user_id="user-7")
        skills_mount = mounts[0]
        assert skills_mount.sub_path == "deer-flow/users/user-7/threads/thread-42/skills"

    def test_pvc_sets_user_scoped_subpath(self, provisioner_module):
        """PVC mode should include user_id in the user-data subPath."""
        provisioner_module.USERDATA_PVC_NAME = "my-pvc"
        mounts = provisioner_module._build_volume_mounts("thread-42", user_id="user-7")
        userdata_mount = mounts[-1]
        assert userdata_mount.sub_path == "deer-flow/users/user-7/threads/thread-42/user-data"

    def test_pvc_defaults_to_default_user_subpath(self, provisioner_module):
        """Older callers should still land under a stable default user namespace."""
        provisioner_module.USERDATA_PVC_NAME = "my-pvc"
        mounts = provisioner_module._build_volume_mounts("thread-42")
        userdata_mount = mounts[-1]
        assert userdata_mount.sub_path == "deer-flow/users/default/threads/thread-42/user-data"

    # ── Managed integration extra mounts ───────────────────────────────

    def test_extra_mount_adds_volume_mount(self, provisioner_module):
        """Controlled extra mounts should be mounted at their requested container path."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            )
        ]

        mounts = provisioner_module._build_volume_mounts("thread-1", extra_mounts=extra_mounts)

        extra_mount = mounts[-1]
        assert extra_mount.name == "extra-0"
        assert extra_mount.mount_path == "/mnt/integrations/lark-cli/config"
        assert extra_mount.read_only is False
        assert extra_mount.sub_path is None

    def test_extra_mount_uses_pvc_subpath(self, provisioner_module):
        """PVC extra mounts should point at the same user-scoped DeerFlow path."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            )
        ]

        mounts = provisioner_module._build_volume_mounts("thread-1", extra_mounts=extra_mounts)

        extra_mount = mounts[-1]
        assert extra_mount.name == "user-data"
        assert extra_mount.sub_path == "deer-flow/users/alice/integrations/lark-cli/config"

    def test_extra_mount_rejects_unknown_container_path(self, provisioner_module):
        """Only first-party managed mount paths are accepted."""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/secrets",
                read_only=False,
            )
        ]

        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module._build_volume_mounts("thread-1", extra_mounts=extra_mounts)

        assert exc_info.value.status_code == 400

    def test_thread_skill_category_mounts_are_unique_in_hostpath_mode(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"

        mounts = provisioner_module._build_volume_mounts(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(provisioner_module),
        )

        mount_paths = [mount.mount_path for mount in mounts]
        assert len(mount_paths) == len(set(mount_paths))
        assert set(mount_paths) == {
            "/mnt/user-data",
            "/mnt/skills/public",
            "/mnt/skills/custom",
            "/mnt/skills/legacy",
            "/mnt/skills/integrations",
        }

    def test_thread_skill_category_mounts_use_userdata_pvc_subpaths(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"

        mounts = provisioner_module._build_volume_mounts(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(provisioner_module),
        )

        skill_mounts = [mount for mount in mounts if mount.mount_path.startswith("/mnt/skills/")]
        assert len(skill_mounts) == 4
        assert all(mount.name != "skills" for mount in mounts)
        assert {mount.sub_path for mount in skill_mounts} == {f"deer-flow/users/alice/threads/thread-1/skills_view/{category}" for category in ("public", "custom", "legacy", "integrations")}

    @pytest.mark.parametrize("use_userdata_pvc", [False, True])
    def test_custom_root_thread_skill_mounts_replace_every_default_path(
        self,
        provisioner_module,
        use_userdata_pvc,
    ):
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc" if use_userdata_pvc else ""
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc" if use_userdata_pvc else ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        skills_root = "/custom-skills"

        mounts = provisioner_module._build_volume_mounts(
            "thread-1",
            user_id="alice",
            extra_mounts=_thread_skill_mounts(
                provisioner_module,
                skills_root,
            ),
            skills_container_path=skills_root,
        )

        mount_paths = {mount.mount_path for mount in mounts}
        assert not any(path.startswith("/mnt/skills") for path in mount_paths)
        assert {f"{skills_root}/{category}" for category in ("public", "custom", "legacy", "integrations")} <= mount_paths

    def test_custom_root_is_used_for_unrestricted_skills_mounts(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""

        mounts = provisioner_module._build_volume_mounts(
            "thread-1",
            skills_container_path="/custom-skills",
        )

        assert {mount.mount_path for mount in mounts if mount.name.startswith("skills-")} == {
            "/custom-skills/public",
            "/custom-skills/custom",
            "/custom-skills/legacy",
        }

    @pytest.mark.parametrize(
        "skills_root",
        [
            "/",
            "relative-skills",
            "//custom-skills",
            "/custom//skills",
            "/custom/../skills",
            "/mnt",
            "/mnt/user-data/skills",
            "/mnt/acp-workspace/skills",
            "/mnt/integrations/lark-cli/skills",
            r"/custom\..\skills",
            "/custom\x00skills",
        ],
    )
    def test_rejects_unsafe_skills_container_roots(
        self,
        provisioner_module,
        skills_root,
    ):
        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module._build_volume_mounts(
                "thread-1",
                skills_container_path=skills_root,
            )

        assert exc_info.value.status_code == 400


# ── Skills PVC subPath template validation ─────────────────────────────


@pytest.mark.parametrize(
    "template",
    [
        "",
        "skills",
        "{user_id}",
        "{user_id:}",
        "deer-flow/users/{user_id}/threads/{thread_id}/skills",
        "users/{user_id}/skills/{user_id}",
    ],
)
def test_skills_subpath_template_accepts_supported_templates(provisioner_module, template):
    """Supported placeholders and literals keep working unchanged."""
    assert provisioner_module._validate_skills_pvc_subpath_template(template) == template


@pytest.mark.parametrize(
    "template",
    [
        "deer-flow/users/{tenant_id}/skills",
        "deer-flow/users/{}/skills",
        "deer-flow/users/{0}/skills",
        "deer-flow/users/{user_id!r}/skills",
        "deer-flow/users/{user_id!s}/skills",
        "deer-flow/users/{user_id:>10}/skills",
        "deer-flow/users/{user_id.__class__}/skills",
        "deer-flow/users/{user_id[0]}/skills",
        "deer-flow/users/{user_id.foo}/skills",
        "deer-flow/users/{{user_id}}/skills",
        "deer-flow/users/{user_id/skills",
        "deer-flow/users/user_id}/skills",
        "/deer-flow/users/{user_id}/skills",
        "../users/{user_id}/skills",
        "deer-flow/users/{user_id}/../../skills",
        r"users\..\{user_id}",
        r"\etc\passwd",
        r"users\{user_id}\skills",
        "users/\x00/{user_id}",
        "users//skills",
        "./users/{user_id}",
        "users/{user_id}/",
    ],
)
def test_skills_subpath_template_rejects_invalid_templates(provisioner_module, template):
    """Unsupported syntax and unsafe rendered paths fail with the variable name."""
    with pytest.raises(RuntimeError, match="SKILLS_PVC_SUBPATH_TEMPLATE"):
        provisioner_module._validate_skills_pvc_subpath_template(template)


@pytest.mark.parametrize(
    "template,error_fragment",
    [
        ("deer-flow/users/{tenant_id}/skills", "field 'tenant_id' is not supported"),
        ("deer-flow/users/{user_id!r}/skills", "must not use a conversion or format spec"),
        ("deer-flow/users/{{user_id}}/skills", "must not contain literal braces"),
        ("/deer-flow/users/{user_id}/skills", "must be relative"),
        ("../users/{user_id}/skills", "must not contain a '..' path segment"),
    ],
)
def test_skills_subpath_template_errors_name_the_problem(provisioner_module, template, error_fragment):
    """Each rejection path keeps its own diagnostic instead of a generic failure."""
    with pytest.raises(RuntimeError, match=error_fragment):
        provisioner_module._validate_skills_pvc_subpath_template(template)


@pytest.mark.parametrize(
    "template",
    [
        "{tenant_id}",
        "{}",
        "{user_id",
        "/deer-flow/{user_id}",
        "../{user_id}",
    ],
)
def test_invalid_skills_subpath_template_fails_at_startup(monkeypatch, request, template):
    """A bad template stops the provisioner at import time, not on the first create."""
    monkeypatch.setenv("SKILLS_PVC_SUBPATH_TEMPLATE", template)
    with pytest.raises(RuntimeError, match="SKILLS_PVC_SUBPATH_TEMPLATE"):
        request.getfixturevalue("provisioner_module")


def test_skills_subpath_template_is_validated_without_pvc_name(monkeypatch, request):
    """Validation runs even when SKILLS_PVC_NAME is empty, so stale config fails fast."""
    monkeypatch.setenv("SKILLS_PVC_NAME", "")
    monkeypatch.setenv("SKILLS_PVC_SUBPATH_TEMPLATE", "{tenant_id}")
    with pytest.raises(RuntimeError, match="SKILLS_PVC_SUBPATH_TEMPLATE"):
        request.getfixturevalue("provisioner_module")


# ── _build_pod integration ─────────────────────────────────────────────


class TestBuildPodVolumes:
    """Integration: _build_pod should wire volumes and mounts correctly."""

    def test_pod_hostpath_has_four_volumes(self, provisioner_module):
        """hostPath Pod spec includes all three stable projection categories."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        pod = provisioner_module._build_pod("sandbox-1", "thread-1")
        assert len(pod.spec.volumes) == 4

    def test_pod_hostpath_has_four_mounts(self, provisioner_module):
        """hostPath container includes all three stable projection categories."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        pod = provisioner_module._build_pod("sandbox-1", "thread-1")
        assert len(pod.spec.containers[0].volume_mounts) == 4

    def test_pod_pvc_has_two_volumes(self, provisioner_module):
        """PVC Pod spec should contain exactly 2 volumes."""
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = ""
        pod = provisioner_module._build_pod("sandbox-1", "thread-1")
        assert len(pod.spec.volumes) == 2

    def test_pod_pvc_has_two_mounts(self, provisioner_module):
        """PVC container should have exactly 2 volume mounts."""
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = ""
        pod = provisioner_module._build_pod("sandbox-1", "thread-1")
        assert len(pod.spec.containers[0].volume_mounts) == 2

    def test_pod_pvc_mode_uses_user_scoped_subpath(self, provisioner_module):
        """Pod should use a user-scoped subPath for PVC user-data."""
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        pod = provisioner_module._build_pod("sandbox-1", "thread-1", user_id="user-7")
        assert pod.spec.volumes[0].persistent_volume_claim is not None
        assert pod.spec.volumes[-1].persistent_volume_claim is not None
        userdata_mount = pod.spec.containers[0].volume_mounts[-1]
        assert userdata_mount.sub_path == "deer-flow/users/user-7/threads/thread-1/user-data"

    def test_pod_includes_extra_mounts(self, provisioner_module):
        """Provisioner-created pods should include managed integration runtime mounts."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=False,
            ),
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/data",
                container_path="/mnt/integrations/lark-cli/data",
                read_only=False,
            ),
        ]

        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=extra_mounts,
        )

        # Three skill projections + user-data (4 base) + 2 extra mounts.
        assert len(pod.spec.volumes) == 6
        mount_paths = {mount.mount_path for mount in pod.spec.containers[0].volume_mounts}
        assert "/mnt/integrations/lark-cli/config" in mount_paths
        assert "/mnt/integrations/lark-cli/data" in mount_paths

    def test_pod_three_way_skills_mount_paths(self, provisioner_module):
        """Ensure public/custom/legacy mount paths are correct."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        pod = provisioner_module._build_pod("sandbox-1", "thread-1")
        mount_paths = {m.name: m.mount_path for m in pod.spec.containers[0].volume_mounts}
        assert mount_paths["skills-public"] == "/mnt/skills/public"
        assert mount_paths["skills-custom"] == "/mnt/skills/custom"
        assert mount_paths["skills-legacy"] == "/mnt/skills/legacy"

    def test_pod_pvc_mode_can_use_user_scoped_skills_subpath(self, provisioner_module):
        """Pod should use a configured user-scoped subPath for PVC skills."""
        provisioner_module.SKILLS_PVC_NAME = "skills-pvc"
        provisioner_module.SKILLS_PVC_SUBPATH_TEMPLATE = "deer-flow/users/{user_id}/threads/{thread_id}/skills"
        provisioner_module.USERDATA_PVC_NAME = "userdata-pvc"
        pod = provisioner_module._build_pod("sandbox-1", "thread-1", user_id="user-7")
        skills_mount = pod.spec.containers[0].volume_mounts[0]
        assert skills_mount.sub_path == "deer-flow/users/user-7/threads/thread-1/skills"


class TestLarkCliInitContainer:
    """Init-container + emptyDir provisioning of the sandbox lark-cli runtime."""

    def test_no_init_container_when_image_unset(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.LARK_CLI_INIT_IMAGE = ""
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            provision_lark_cli_runtime=True,
        )
        assert not pod.spec.init_containers
        volume_names = {v.name for v in pod.spec.volumes}
        assert provisioner_module.LARK_CLI_RUNTIME_VOLUME_NAME not in volume_names

    def test_no_init_container_when_flag_disabled(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.LARK_CLI_INIT_IMAGE = "deer-flow/lark-cli-init:v1.0.65"
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            provision_lark_cli_runtime=False,
        )
        assert not pod.spec.init_containers

    def test_init_container_and_emptydir_when_enabled(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.LARK_CLI_INIT_IMAGE = "deer-flow/lark-cli-init:v1.0.65"
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            provision_lark_cli_runtime=True,
        )

        # emptyDir volume shared by init + sandbox containers.
        runtime_volumes = [v for v in pod.spec.volumes if v.name == provisioner_module.LARK_CLI_RUNTIME_VOLUME_NAME]
        assert len(runtime_volumes) == 1
        assert runtime_volumes[0].empty_dir is not None

        # Exactly one init container, pointing at the configured image and
        # writing the runtime path.
        assert pod.spec.init_containers is not None
        assert len(pod.spec.init_containers) == 1
        init = pod.spec.init_containers[0]
        assert init.image == "deer-flow/lark-cli-init:v1.0.65"
        assert init.security_context.privileged is False
        assert init.security_context.allow_privilege_escalation is False
        init_capabilities = init.security_context.capabilities
        assert init_capabilities is None or (init_capabilities.drop == ["ALL"] and not init_capabilities.add)
        init_mount = init.volume_mounts[0]
        assert init_mount.name == provisioner_module.LARK_CLI_RUNTIME_VOLUME_NAME
        assert init_mount.mount_path == provisioner_module.LARK_CLI_RUNTIME_CONTAINER_PATH
        assert init_mount.read_only is False

        # Sandbox container gets a read-only runtime mount at the same path.
        sandbox_runtime_mounts = [m for m in pod.spec.containers[0].volume_mounts if m.name == provisioner_module.LARK_CLI_RUNTIME_VOLUME_NAME]
        assert len(sandbox_runtime_mounts) == 1
        assert sandbox_runtime_mounts[0].mount_path == provisioner_module.LARK_CLI_RUNTIME_CONTAINER_PATH
        assert sandbox_runtime_mounts[0].read_only is True

    def test_runtime_extra_mount_dropped_when_init_container_enabled(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_INIT_IMAGE = "deer-flow/lark-cli-init:v1.0.65"
        extra_mounts = [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=True,
            ),
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config/locks",
                container_path="/mnt/integrations/lark-cli/config/locks",
                read_only=False,
            ),
            provisioner_module.ExtraMount(
                host_path="/state/integrations/lark-cli/sandbox-cli",
                container_path="/mnt/integrations/lark-cli/runtime",
                read_only=True,
            ),
        ]

        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=extra_mounts,
            provision_lark_cli_runtime=True,
        )

        # The read-only credential config and nested writable locks mounts stay;
        # the hostPath runtime extra mount is replaced by the emptyDir supplied
        # by the init container (so the runtime path is not backed by an extra-*
        # hostPath volume).
        runtime_mounts = [m for m in pod.spec.containers[0].volume_mounts if m.mount_path == "/mnt/integrations/lark-cli/runtime"]
        assert len(runtime_mounts) == 1
        assert runtime_mounts[0].name == provisioner_module.LARK_CLI_RUNTIME_VOLUME_NAME
        sandbox_mount_order = [m.mount_path for m in pod.spec.containers[0].volume_mounts]
        sandbox_mounts = {m.mount_path: m for m in pod.spec.containers[0].volume_mounts}
        assert sandbox_mounts["/mnt/integrations/lark-cli/config"].read_only is True
        assert sandbox_mounts["/mnt/integrations/lark-cli/config/locks"].read_only is False
        assert sandbox_mount_order.index("/mnt/integrations/lark-cli/config") < sandbox_mount_order.index("/mnt/integrations/lark-cli/config/locks")


class TestLarkCliBrokerSidecar:
    """Broker sidecar provisioning of the sandbox lark-cli runtime (Pattern B)."""

    @staticmethod
    def _credential_mounts(provisioner_module):
        return [
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config",
                container_path="/mnt/integrations/lark-cli/config",
                read_only=True,
            ),
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/config/locks",
                container_path="/mnt/integrations/lark-cli/config/locks",
                read_only=False,
            ),
            provisioner_module.ExtraMount(
                host_path="/state/users/alice/integrations/lark-cli/data",
                container_path="/mnt/integrations/lark-cli/data",
                read_only=False,
            ),
        ]

    def test_broker_request_rejected_when_image_unset(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.LARK_CLI_BROKER_IMAGE = ""
        with pytest.raises(provisioner_module.HTTPException) as error:
            provisioner_module._build_pod("sandbox-1", "thread-1", provision_lark_cli_broker=True)
        assert error.value.status_code == 503

    def test_no_sidecar_when_flag_disabled(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            provision_lark_cli_broker=False,
        )
        container_names = {c.name for c in pod.spec.containers}
        assert "lark-cli-broker" not in container_names

    def test_broker_sidecar_and_shim_when_enabled(self, provisioner_module):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=self._credential_mounts(provisioner_module),
            provision_lark_cli_broker=True,
        )

        # Shim init container from the broker image.
        assert pod.spec.init_containers is not None
        assert len(pod.spec.init_containers) == 1
        init = pod.spec.init_containers[0]
        assert init.name == "lark-cli-shim-init"
        assert init.image == "deer-flow/lark-cli-broker:v1.0.65"
        assert init.args == ["install-shim", provisioner_module.LARK_CLI_RUNTIME_CONTAINER_PATH]
        assert init.security_context.privileged is False
        assert init.security_context.allow_privilege_escalation is False
        # The sandbox capability set must not leak onto the trusted Lark
        # containers; tightening them to drop ALL without adding anything is
        # still fine.
        init_capabilities = init.security_context.capabilities
        assert init_capabilities is None or (init_capabilities.drop == ["ALL"] and not init_capabilities.add)

        # Broker sidecar alongside the sandbox container.
        sidecars = [c for c in pod.spec.containers if c.name == "lark-cli-broker"]
        assert len(sidecars) == 1
        sidecar = sidecars[0]
        assert sidecar.image == "deer-flow/lark-cli-broker:v1.0.65"
        assert sidecar.args == ["serve"]
        assert sidecar.security_context.privileged is False
        assert sidecar.security_context.allow_privilege_escalation is False
        sidecar_capabilities = sidecar.security_context.capabilities
        assert sidecar_capabilities is None or (sidecar_capabilities.drop == ["ALL"] and not sidecar_capabilities.add)
        # Credentials mounted into the sidecar only.
        sidecar_mount_order = [m.mount_path for m in sidecar.volume_mounts]
        sidecar_mounts = {m.mount_path: m for m in sidecar.volume_mounts}
        sidecar_paths = set(sidecar_mounts)
        assert provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH in sidecar_paths
        assert provisioner_module.LARK_BROKER_SIDECAR_LOCKS_PATH in sidecar_paths
        assert provisioner_module.LARK_BROKER_SIDECAR_DATA_PATH in sidecar_paths
        assert sidecar_mounts[provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH].read_only is True
        assert sidecar_mounts[provisioner_module.LARK_BROKER_SIDECAR_LOCKS_PATH].read_only is False
        assert sidecar_mount_order.index(provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH) < sidecar_mount_order.index(provisioner_module.LARK_BROKER_SIDECAR_LOCKS_PATH)

        # Sandbox container: runtime shim mount + broker URL env, NO config/data.
        sandbox = pod.spec.containers[0]
        sandbox_paths = {m.mount_path for m in sandbox.volume_mounts}
        assert provisioner_module.LARK_CLI_RUNTIME_CONTAINER_PATH in sandbox_paths
        assert "/mnt/integrations/lark-cli/config" not in sandbox_paths
        assert "/mnt/integrations/lark-cli/config/locks" not in sandbox_paths
        assert "/mnt/integrations/lark-cli/data" not in sandbox_paths
        env = {e.name: e.value for e in (sandbox.env or [])}
        assert env.get("DEERFLOW_LARK_BROKER_URL") == provisioner_module.LARK_BROKER_URL

    def test_custom_skills_root_is_compatible_with_broker_credentials(
        self,
        provisioner_module,
    ):
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        skills_root = "/custom-skills"

        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=[
                *_thread_skill_mounts(
                    provisioner_module,
                    skills_root,
                ),
                *self._credential_mounts(provisioner_module),
            ],
            skills_container_path=skills_root,
            provision_lark_cli_broker=True,
        )

        sandbox_mount_paths = {mount.mount_path for mount in pod.spec.containers[0].volume_mounts}
        assert not any(path.startswith("/mnt/skills") for path in sandbox_mount_paths)
        assert {f"{skills_root}/{category}" for category in ("public", "custom", "legacy", "integrations")} <= sandbox_mount_paths
        sidecar = next(container for container in pod.spec.containers if container.name == "lark-cli-broker")
        assert {mount.mount_path for mount in sidecar.volume_mounts} == {
            provisioner_module.LARK_BROKER_SIDECAR_CONFIG_PATH,
            provisioner_module.LARK_BROKER_SIDECAR_LOCKS_PATH,
            provisioner_module.LARK_BROKER_SIDECAR_DATA_PATH,
        }

    def test_broker_supersedes_init_container(self, provisioner_module):
        """Both images set + both flags on → broker wins (shim init, sidecar)."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_INIT_IMAGE = "deer-flow/lark-cli-init:v1.0.65"
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=self._credential_mounts(provisioner_module),
            provision_lark_cli_runtime=True,
            provision_lark_cli_broker=True,
        )
        assert pod.spec.init_containers[0].name == "lark-cli-shim-init"
        assert any(c.name == "lark-cli-broker" for c in pod.spec.containers)

    def test_broker_sidecar_forwards_subcommand_denylist_when_configured(self, provisioner_module):
        """When DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS is set on the provisioner,
        it is forwarded to the broker sidecar so it can refuse secret-dump
        subcommands (issue #4338 hardening)."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        provisioner_module.LARK_CLI_BROKER_DENY_SUBCOMMANDS = "config show, auth token"
        try:
            pod = provisioner_module._build_pod(
                "sandbox-1",
                "thread-1",
                user_id="alice",
                extra_mounts=self._credential_mounts(provisioner_module),
                provision_lark_cli_broker=True,
            )
            sidecar = next(c for c in pod.spec.containers if c.name == "lark-cli-broker")
            env = {e.name: e.value for e in (sidecar.env or [])}
            assert env.get("DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS") == "config show, auth token"
        finally:
            provisioner_module.LARK_CLI_BROKER_DENY_SUBCOMMANDS = ""

    def test_broker_sidecar_omits_denylist_env_when_unset(self, provisioner_module):
        """Empty denylist ⇒ no env var (nothing blocked, no behavior change)."""
        provisioner_module.SKILLS_PVC_NAME = ""
        provisioner_module.USERDATA_PVC_NAME = ""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        provisioner_module.LARK_CLI_BROKER_IMAGE = "deer-flow/lark-cli-broker:v1.0.65"
        provisioner_module.LARK_CLI_BROKER_DENY_SUBCOMMANDS = ""
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            user_id="alice",
            extra_mounts=self._credential_mounts(provisioner_module),
            provision_lark_cli_broker=True,
        )
        sidecar = next(c for c in pod.spec.containers if c.name == "lark-cli-broker")
        env = {e.name for e in (sidecar.env or [])}
        assert "DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS" not in env


# ── host-path style contract ────────────────────────────────────────────


class TestHostPathStyle:
    """join_host_path and friends keep POSIX bases POSIX on any host OS.

    CI runs on Linux, where the old native-path code already behaved; these
    pins guard the Windows-host failure mode hostPath assertions could not
    see when they normalized with posix_path().
    """

    def test_join_host_path_keeps_posix_base_posix(self, provisioner_module):
        assert provisioner_module.join_host_path("/state", "users", "x") == "/state/users/x"
        assert provisioner_module.join_host_path("/state/", "users") == "/state/users"
        assert provisioner_module.join_host_path("/state") == "/state"

    def test_join_host_path_keeps_windows_base_windows(self, provisioner_module):
        assert provisioner_module.join_host_path(r"C:\state", "users") == r"C:\state\users"
        assert provisioner_module.join_host_path(r"\\server\share", "users") == r"\\server\share\users"
        assert provisioner_module.join_host_path("//server/share/state", "users") == r"\\server\share\state\users"

    def test_norm_host_path_collapses_posix_segments(self, provisioner_module):
        assert provisioner_module._norm_host_path("/state/./users") == "/state/users"
        assert provisioner_module._norm_host_path("/state/users/../x") == "/state/x"

    def test_is_abs_host_path_judges_each_style_by_its_own_rules(self, provisioner_module):
        assert provisioner_module._is_abs_host_path("/state/users")
        assert not provisioner_module._is_abs_host_path("state/users")
        assert provisioner_module._is_abs_host_path(r"C:\state")

    def test_is_path_under_base_posix(self, provisioner_module):
        assert provisioner_module._is_path_under_base("/state/users/a", "/state")
        assert not provisioner_module._is_path_under_base("/stateevil/a", "/state")
        assert not provisioner_module._is_path_under_base("/state/users/a", "")

    def test_host_base_dir_from_threads_path(self, provisioner_module):
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = ""
        provisioner_module.THREADS_HOST_PATH = "/state/threads"
        assert provisioner_module._host_base_dir_for_extra_mounts() == "/state"


class TestWindowsHostSimulation:
    """Simulate a Windows host by swapping the module's os.path to ntpath.

    The POSIX branches never touch os.path, so pod-spec hostPath values stay
    forward-slashed even when the provisioner process runs on Windows;
    before the native-path fix, os.path.normpath re-spelled /state/... with
    backslashes exactly here.
    """

    @pytest.fixture()
    def windows_host(self, monkeypatch, provisioner_module):
        import ntpath

        monkeypatch.setattr(provisioner_module.os, "path", ntpath)
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/state"
        return provisioner_module

    def test_join_host_path_ignores_host_os(self, windows_host):
        assert windows_host.join_host_path("/state", "users", "x") == "/state/users/x"

    def test_host_base_dir_ignores_host_os(self, windows_host):
        assert windows_host._host_base_dir_for_extra_mounts() == "/state"

    def test_extra_mount_validation_ignores_host_os(self, windows_host):
        mounts = windows_host._validated_extra_mounts(
            [windows_host.ExtraMount(host_path="/state/users/alice/config", container_path="/mnt/integrations/lark-cli/config", read_only=True)],
            skills_container_path="/mnt/skills",
        )
        assert mounts[0].host_path == "/state/users/alice/config"


class TestPathAndIdentifierHardening:
    """Reject traversal, backslash confusion under POSIX bases, and unsafe IDs."""

    @pytest.mark.parametrize(
        "host_path",
        [
            r"/.deer-flow\users\victim",
            "/.deer-flow/users/victim\x00",
            r"\\server\share\users\alice",
            "//server/share/users/alice",
            "///etc/passwd",
        ],
    )
    def test_posix_base_rejects_backslash_and_nul_extra_mounts(self, provisioner_module, host_path):
        """A backslash, NUL, or UNC path must not bypass a POSIX base directory."""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "/.deer-flow"
        assert not provisioner_module._is_path_under_base(host_path, "/.deer-flow")
        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module._validated_extra_mounts(
                [
                    provisioner_module.ExtraMount(
                        host_path=host_path,
                        container_path="/mnt/integrations/lark-cli/config",
                        read_only=True,
                    )
                ]
            )
        assert exc_info.value.status_code == 400
        with pytest.raises(provisioner_module.HTTPException) as pvc_exc:
            provisioner_module._extra_mount_pvc_sub_path(host_path)
        assert pvc_exc.value.status_code == 400

    @pytest.mark.parametrize(
        ("base_dir", "host_path", "expected_host_path", "expected_sub_path"),
        [
            (
                r"C:\state",
                r"C:\state\users\alice\integrations\lark-cli\config",
                r"C:\state\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
            (
                r"C:\state",
                "C:/state/users/alice/integrations/lark-cli/config",
                r"C:\state\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
            (
                r"\\server\share",
                r"\\server\share\users\alice\integrations\lark-cli\config",
                r"\\server\share\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
            (
                "//server/share/state",
                r"\\server\share\state\users\alice\integrations\lark-cli\config",
                r"\\server\share\state\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
            (
                "//server/share/state",
                "//server/share/state/users/alice/integrations/lark-cli/config",
                r"\\server\share\state\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
            (
                r"\\server\share\state",
                "//server/share/state/users/alice/integrations/lark-cli/config",
                r"\\server\share\state\users\alice\integrations\lark-cli\config",
                "deer-flow/users/alice/integrations/lark-cli/config",
            ),
        ],
    )
    def test_windows_base_accepts_legitimate_windows_mounts_and_normalizes_pvc_subpath(
        self,
        provisioner_module,
        base_dir,
        host_path,
        expected_host_path,
        expected_sub_path,
    ):
        """Real Windows drive/UNC bases stay supported and always emit POSIX PVC subPaths."""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = base_dir
        mounts = provisioner_module._validated_extra_mounts(
            [
                provisioner_module.ExtraMount(
                    host_path=host_path,
                    container_path="/mnt/integrations/lark-cli/config",
                    read_only=True,
                )
            ]
        )
        assert mounts[0].host_path == expected_host_path
        sub_path = provisioner_module._extra_mount_pvc_sub_path(mounts[0].host_path)
        assert sub_path == expected_sub_path
        assert "\\" not in sub_path

    @pytest.mark.parametrize(
        "host_path",
        [
            r"\\server\other\state\users\alice",
            r"\\server\share\state\..\other",
            r"\\evil\share\state\users\alice",
            "/etc/passwd",
        ],
    )
    def test_forward_slash_unc_base_rejects_out_of_base_mounts(self, provisioner_module, host_path):
        """Forward-slash UNC bases reject cross-share, traversal, and POSIX mounts."""
        provisioner_module.DEER_FLOW_HOST_BASE_DIR = "//server/share/state"
        assert not provisioner_module._is_path_under_base(host_path, "//server/share/state")
        with pytest.raises(provisioner_module.HTTPException) as exc_info:
            provisioner_module._validated_extra_mounts(
                [
                    provisioner_module.ExtraMount(
                        host_path=host_path,
                        container_path="/mnt/integrations/lark-cli/config",
                        read_only=True,
                    )
                ]
            )
        assert exc_info.value.status_code == 400
        with pytest.raises(provisioner_module.HTTPException) as pvc_exc:
            provisioner_module._extra_mount_pvc_sub_path(host_path)
        assert pvc_exc.value.status_code == 400

    @pytest.mark.parametrize(
        "path",
        [
            "///etc/passwd",
            "//onlyone",
            "//onlyone/",
            "//./share",
            "//../share",
            "//server/.",
            "//server/..",
            "//server//share",
            "/.deer-flow",
        ],
    )
    def test_malformed_forward_slash_paths_are_not_windows_unc_roots(self, provisioner_module, path):
        """Malformed // paths and POSIX roots must not be misclassified as Windows UNC roots."""
        assert not provisioner_module._is_windows_host_path(path)

    @pytest.mark.parametrize("bad_id", ["../../etc", "bad_id", "UPPER", "-leading", "trailing-", "a" * 52, "abc\n"])
    def test_k8s_name_helpers_reject_unsafe_sandbox_ids(self, provisioner_module, bad_id):
        for helper in (provisioner_module._pod_name, provisioner_module._svc_name, provisioner_module._build_service):
            with pytest.raises(provisioner_module.HTTPException) as exc_info:
                helper(bad_id)
            assert exc_info.value.status_code == 400

    @pytest.mark.parametrize("bad_thread_id", ["../../etc", "", "a" * 65, "thread\n"])
    def test_volume_helpers_reject_unsafe_thread_ids(self, provisioner_module, bad_thread_id):
        for helper in (
            provisioner_module._thread_directory_name,
            provisioner_module._build_volumes,
            provisioner_module._build_volume_mounts,
        ):
            with pytest.raises(provisioner_module.HTTPException) as exc_info:
                helper(bad_thread_id)
            assert exc_info.value.status_code == 400

    @pytest.mark.parametrize("bad_user_id", ["../victim", "", "user\n"])
    def test_volume_helpers_reject_unsafe_user_ids(self, provisioner_module, bad_user_id):
        for helper in (provisioner_module._build_volumes, provisioner_module._build_volume_mounts):
            with pytest.raises(provisioner_module.HTTPException) as exc_info:
                helper("thread-1", user_id=bad_user_id)
            assert exc_info.value.status_code == 400
