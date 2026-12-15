#!/usr/bin/env python3
'''
Clean devices data on a NetBox platform using `pynetbox` library

Main function to import:
    clean(nb_session, data):
        - nb_session: pynetbox API session
        - data: dictionary containing 'devices' list (YAML format)

Checks:
    1. Checking if the device corresponds to required device type
    2. Checking if all the default interfaces are present
Supports:
    - Deckmission the device that fails check 1
    - Deleting the devices that fail the checks
'''

import logging, re
from typing import Optional, Tuple, Any

from pynetbox.core.api import Api as NetBoxApi

from pynetbox_functions import (
    _delete_netbox_obj,
    _cache_devices
)

# Get logger
logger = logging.getLogger(__name__)

_VC_POS_PATTERN = re.compile(r"\{vc_position(?::([^}]+))?\}")
_MEMBER_ONE_PATTERN = re.compile(r"^((?:.*\D)?)1/(\d+(?:/\d+)*)$")
_ACTUAL_MEMBER_PATTERN = re.compile(r"^(?:.*\D)?([1-9]\d*)/\d+(?:/\d+)*$")


def _infer_vc_position(existing_device: object, actual_names: set[str]) -> Optional[int]:
    """Return NetBox vc_position if set; otherwise infer a single stack member index from actual interfaces."""
    vc_position = getattr(existing_device, "vc_position", None)
    if vc_position is not None:
        return vc_position

    found_members = {
        int(m.group(1))
        for name in actual_names
        if (m := _ACTUAL_MEMBER_PATTERN.match(name))
    }
    if len(found_members) == 1:
        return next(iter(found_members))

    return None

def _resolve_template_name(
    template_name: str,
    vc_position: Optional[int],
    prefix_numeric_ports: bool = False,
) -> str:
    """
    Resolve template interface names for stacked/VC devices:
    1. Expand {vc_position} / {vc_position:<default>} placeholders.
    2. Prefix bare numeric ports (e.g. '1' -> '7/1', '1/1') on stacked switches.
    3. Shift hardcoded member-1 prefixes (e.g. 'GigabitEthernet1/0/1' -> '2/0/1').
    """
    if _VC_POS_PATTERN.search(template_name):
        def _replace(match: re.Match) -> str:
            if vc_position is not None:
                return str(vc_position)
            default = match.group(1)
            return default if default is not None else match.group(0)

        return _VC_POS_PATTERN.sub(_replace, template_name)

    if vc_position is not None and prefix_numeric_ports and template_name.isdigit():
        return f"{vc_position}/{template_name}"

    if vc_position is not None and vc_position != 1:
        return _MEMBER_ONE_PATTERN.sub(rf"\g<1>{vc_position}/\g<2>", template_name)

    return template_name

def _is_already_decommissioned(
    nb_session: NetBoxApi,
    hostname: str,
    new_device_type: Optional[str],
    new_serial: Optional[str],
) -> Optional[str]:
    """
    Check if the incoming device matches a device that is already decommissioned.

    Returns:
        The matching decommissioned device's name if found, otherwise None.
    """
    # 1. Check for an existing '{hostname}-decom' record of the same device type
    decom_candidates = nb_session.dcim.devices.filter(
        name=f"{hostname}-decom",
        status="decommissioning",
    )
    for dev in decom_candidates:
        dev_type = getattr(dev.device_type, "slug", None)
        dev_serial = (getattr(dev, "serial", None) or "").strip() or None
        if dev_type == new_device_type and (new_serial is None or new_serial == dev_serial):
            return dev.name

    # 2. If incoming device has a serial, check if that serial is already decommissioned
    if new_serial:
        serial_candidates = nb_session.dcim.devices.filter(
            serial=new_serial,
            status="decommissioning",
        )
        for dev in serial_candidates:
            return dev.name

    return None

def _check_device_type(
    nb_session: NetBoxApi,
    device_dict: dict,
    existing_device: object,
) -> Optional[str]:
    """
    Compare an incoming device against an existing NetBox device with the same hostname.

    - Skips the change if the incoming device matches an already-decommissioned record.
    - Decommissions and renames the existing device on a genuine type or serial change.
    - Validates template interfaces when type and serial match, deleting if incomplete.
    """
    hostname = existing_device.name

    old_device_type = getattr(existing_device.device_type, "slug", None)
    new_device_type = device_dict.get("device_type")
    if isinstance(new_device_type, dict):
        new_device_type = new_device_type.get("slug")

    old_serial = (getattr(existing_device, "serial", None) or "").strip() or None
    new_serial = (device_dict.get("serial") or "").strip() or None

    type_mismatch = old_device_type != new_device_type
    serial_mismatch = (new_serial is not None) and (new_serial != old_serial)

    # 1. Hardware upgrade / replacement
    if type_mismatch or serial_mismatch:
        # Guard against stale data re-introducing an already-decommissioned device
        prior_decom = _is_already_decommissioned(
            nb_session, hostname, new_device_type, new_serial
        )
        if prior_decom:
            logger.warning(
                f"Ignoring stale hardware change for {hostname} "
                f"({old_device_type} -> {new_device_type}, serial: {old_serial} -> {new_serial}): "
                f"incoming device matches already-decommissioned '{prior_decom}'."
            )
            return None

        decom_name = old_serial if old_serial else f"{hostname}-decom"
        logger.info(
            f"Hardware change detected for {hostname} "
            f"(type: {old_device_type} -> {new_device_type}, "
            f"serial: {old_serial} -> {new_serial}). "
            f"Decommissioning as '{decom_name}'."
        )

        # Remove any pre-existing duplicate holding the target decom_name
        duplicates = nb_session.dcim.devices.filter(name=decom_name)
        for dup in duplicates:
            if dup.id != existing_device.id:
                logger.info(
                    f"Deleting existing duplicate device '{decom_name}' (ID: {dup.id})."
                )
                _delete_netbox_obj(dup)

        existing_device.name = decom_name
        existing_device.status = "decommissioning"
        existing_device.save()
        return existing_device.name

    # 2. Same device type & serial: validate interfaces against the device type template
    logger.info(
        f"Device type and serial match for {hostname} ({old_device_type}). "
        "Checking template interfaces..."
    )

    actual_interfaces = list(
        nb_session.dcim.interfaces.filter(device_id=existing_device.id)
    )
    actual_names = {iface.name for iface in actual_interfaces}

    templates = list(
        nb_session.dcim.interface_templates.filter(
            device_type_id=existing_device.device_type.id
        )
    )
    vc_position = _infer_vc_position(existing_device, actual_names)
    prefix_numeric_ports = (
        vc_position is not None
        and any(name.startswith(f"{vc_position}/") for name in actual_names)
    )
    expected_names = {
        _resolve_template_name(tpl.name, vc_position, prefix_numeric_ports) 
        for tpl in templates
    }

    missing_interfaces = expected_names - actual_names

    if not missing_interfaces:
        logger.info(
            f"All {len(expected_names)} template interfaces exist on {hostname}. Keeping device."
        )
        return None

    logger.info(
        f"Template mismatch on {hostname}: missing {len(missing_interfaces)} interface(s) "
        f"({sorted(missing_interfaces)}). Deleting device for recreation."
    )
    _delete_netbox_obj(existing_device)
    return hostname

def clean(nb_session: NetBoxApi, data: dict) -> list[str]:
    """
    Handle device conflicts in the Netbox database and devices to add.

    Args:
        nb_session: pynetbox API session
        data: dictionary containing:
            - 'devices': list of device configurations
            - 'chassis' (optional): list of virtual chassis definitions
        
    Returns:
        List of modified device objects
    """
    # Cache data before loops
    devices_data = data.get('devices', [])
    device_names = [s.get('name') for s in devices_data if s.get('name')]

    logger.debug(f"Caching {len(device_names)} devices...")
    existing_devices = _cache_devices(nb_session, device_names)
    logger.debug(f"Found {len(existing_devices)} existing devices in cache")

    # Variables
    wrong_type_devices = []

    for device_dict in devices_data:
        device_name = device_dict.get('name')
        if not device_name:
            logger.warning("Skipping device with missing 'name' field")
            error_count += 1
            continue
    
        # Check if device exists and has issues
        existing_device = existing_devices.get(device_name)
        if existing_device:
            device_type_resolve = _check_device_type(nb_session, device_dict, existing_device)

            if device_type_resolve:
                wrong_type_devices.append(device_name)

    logger.info(f"Found conflicting devices: {wrong_type_devices}")
    logger.info(
        f"Operations complete:\n" 
        f" \u2713 Updated {len(wrong_type_devices)} conflicting devices"
    )           
    return wrong_type_devices

if __name__ == '__main__':
    from pynetbox_functions import _main
    _main("Clean redundant devices on a NetBox server", clean)

    #from pynetbox_functions import _debug
    #_debug(clean)