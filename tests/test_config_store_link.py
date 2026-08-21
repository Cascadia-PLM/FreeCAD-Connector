import json
import os

from cascadia_plm.plm.config_manager import TO_FREECAD, CascadiaConfig, ConfigManager, DesignContext, PropertyMapping
from cascadia_plm.plm.credential_store import CredentialStore
from cascadia_plm.plm.document_link import ALL_LINK_KEYS, DocumentLink, P_ITEM_ID, P_LAST_SYNC


def test_config_round_trip_and_dedupe(tmp_path):
    cm = ConfigManager(str(tmp_path))
    cm.load()
    cm.config.cascadia_url = "http://srv:3001/"
    cm.config.context_by_design["d1"] = DesignContext(design_id="d1", design_code="TDJ", main_branch_id="m1")
    cm.config.branch_labels["b1"] = "ECO-1"
    cm.config.property_mappings.append(PropertyMapping("Label", "name", "ToPlm"))  # duplicate of a default
    cm.save()
    cm2 = ConfigManager(str(tmp_path))
    cm2.load()
    assert cm2.config.cascadia_url == "http://srv:3001/"
    assert cm2.config.context_by_design["d1"].main_branch_id == "m1"
    assert cm2.config.branch_labels == {"b1": "ECO-1"}
    assert sum(1 for m in cm2.config.property_mappings if (m.freecad_property, m.cascadia_field) == ("Label", "name")) == 1


def test_config_tolerates_corrupt_file_and_solidworks_direction_names(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{not json", encoding="utf-8")
    cm = ConfigManager(str(tmp_path))
    cm.load()
    assert cm.config.cascadia_url  # defaults survived
    p.write_text(json.dumps({"property_mappings": [{"SolidWorksProperty": "Revision", "CascadiaField": "revision",
                                                    "direction": "ToSolidWorks"}]}), encoding="utf-8")
    cm.load()
    assert cm.config.property_mappings[0].direction == TO_FREECAD


def test_credential_store_file_fallback(tmp_path):
    store = CredentialStore(fallback_dir=str(tmp_path), force_file=True)
    assert store.load("http://a") is None
    store.save("http://a/", "csc_x", "k1")
    c = store.load("HTTP://A")  # normalised
    assert c.api_key == "csc_x" and c.key_id == "k1"
    store.delete("http://a")
    assert store.load("http://a") is None


def test_document_link_meta_round_trip_and_clear():
    link = DocumentLink(item_id="wc1", master_id="m", item_number="PN-1", revision=None, state="Draft",
                        design_id="d", branch_id="b", file_id=None)
    meta = link.apply_to_meta({"Other": "keep", "CascadiaPLM_Revision": "stale"})
    assert meta["Other"] == "keep" and meta[P_ITEM_ID] == "wc1" and "CascadiaPLM_Revision" not in meta
    assert P_LAST_SYNC in meta
    back = DocumentLink.from_meta(meta)
    assert back.item_id == "wc1" and back.branch_id == "b" and back.revision is None and back.last_sync
    cleared = DocumentLink.cleared_meta(meta)
    assert cleared == {"Other": "keep"} and not any(k in cleared for k in ALL_LINK_KEYS)
    assert DocumentLink.from_meta({"Other": "x"}) is None


def test_file_manager_cache_and_dirty_detection(file_manager, tmp_path):
    f = tmp_path / "workspace" / "TDJ" / "PN-1.FCStd"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"v1")
    assert file_manager.is_locally_modified(str(f))  # unknown = dirty
    e = file_manager.get_or_create_entry(str(f))
    e.item_id = "i"
    file_manager.mark_synced(e, "fid", 1, "serverhash")
    assert not file_manager.is_locally_modified(str(f))
    f.write_bytes(b"v2")
    assert file_manager.is_locally_modified(str(f))
    file_manager.refresh_local_hash(str(f))
    assert not file_manager.is_locally_modified(str(f))
    # persisted + case-insensitive key
    fm2 = type(file_manager)(file_manager._config, file_manager._logger)
    assert fm2.get_entry(str(f).upper()).server_file_id == "fid"
    assert fm2.get_local_path_for("TDJ: robot/arm", "x.FCStd").endswith(os.path.join("TDJ_ robot_arm", "x.FCStd"))
    file_manager.set_read_only(str(f), True)
    assert not os.access(str(f), os.W_OK)
    file_manager.set_read_only(str(f), False)
    assert os.access(str(f), os.W_OK)
    file_manager.remove_entry(str(f))
    assert file_manager.get_entry(str(f)) is None
