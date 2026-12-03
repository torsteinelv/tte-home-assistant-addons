import requests
import os
import sys
import logging
from pysolarmanv5 import PySolarmanV5
import time
import json

# Configure logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Log to stdout with a simple format
handler = logging.StreamHandler(sys.stdout)
handler.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)

def load_config(config_path):
    """Load configuration from the JSON file."""
    with open(config_path, "r") as file:
        return json.load(file)

def get_environment_variable(key, default=None):
    """Get environment variable with a default value."""
    return os.environ.get(key, default)

def get_inverter_values(ip_address, serial_number):
    """Get current values from the inverter."""
    return PySolarmanV5(ip_address, serial_number, port=8899, mb_slave_id=1, verbose=False)

def update_inverter_register(modbus, register_addr, new_value):
    """Update register value in the inverter."""
    write = modbus.write_multiple_holding_registers(register_addr, values=[new_value])
    return write

def parse_register_ranges(spec):
    """Parse "142-150,210,244-283" into a list of (start, count) blocks."""
    blocks = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            first, last = (int(x, 0) for x in part.split("-", 1))
        else:
            first = last = int(part, 0)
        if first < 0 or last < first or last > 0xFFFF:
            raise ValueError(f"Invalid register range: {part}")
        # Read at most 40 registers per request
        for start in range(first, last + 1, 40):
            blocks.append((start, min(40, last + 1 - start)))
    return blocks


def dump_registers(ip_address, serial_number, spec):
    """Read the given holding registers and log them. Never writes."""
    if not spec:
        return
    try:
        blocks = parse_register_ranges(spec)
    except ValueError as e:
        logger.error(f"dump_registers: {e}")
        return
    try:
        modbus = get_inverter_values(ip_address, serial_number)
        for start, count in blocks:
            values = modbus.read_holding_registers(register_addr=start, quantity=count)
            for offset, value in enumerate(values):
                reg = start + offset
                logger.info(f"Register {reg} (0x{reg:04X}) = {value}")
            time.sleep(1)
    except Exception as e:
        logger.error(f"dump_registers: error reading inverter: {e}")


def main():
    # Define the path to the JSON file
    config_path = get_environment_variable("CONFIG_PATH", "/data/options.json")

    # Load configuration
    try:
        config_data = load_config(config_path)
    except FileNotFoundError:
        logger.error(f"Configuration file not found: {config_path}")
        sys.exit(1)
    except json.JSONDecodeError:
        logger.error(f"Error decoding JSON configuration file: {config_path}")
        sys.exit(1)

    # Access specific values from the configuration
    token = get_environment_variable("SUPERVISOR_TOKEN")
    ip_address = config_data.get("ip")
    serial_number = int(config_data.get("serialnumber", 0))

    # Check if required configuration values are present
    if not all((ip_address, serial_number, token)):
        logger.error("Configuration values 'ip_address', 'serial_number', or 'token' are missing.")
        sys.exit(1)

    logger.info(f"Configuration values: IP={ip_address}, Serial Number={serial_number}")

    # Read-only: log the registers listed in dump_registers once at startup
    dump_registers(ip_address, serial_number, config_data.get("dump_registers"))

    # Home Assistant REST API URL
    url = "http://supervisor/core/api"

    # Entity IDs to retrieve the states for
    entity_id = "input_text.emhass_deye_set_soc"
    hass_deye_charge_amps = "input_text.emhass_deye_charge_amps"

    # Initialize previous states
    prev_state = None
    prev_state2 = None

    # Main loop
    while True:
        try:
            # Send HTTP GET requests to Home Assistant API to retrieve the states
            response = requests.get(f"{url}/states/{entity_id}", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            response2 = requests.get(f"{url}/states/{hass_deye_charge_amps}", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

            response.raise_for_status()
            response2.raise_for_status()
        except requests.RequestException as e:
            logger.error(f"HTTP request error: {e}")
            time.sleep(60)
            continue

        # Extract the states from the response JSON
        state = response.json().get("state")
        state2 = response2.json().get("state")

        # If the states have not changed, skip this iteration
        if state == prev_state and state2 == prev_state2:
            logger.debug("States have not changed, skipping iteration")
            time.sleep(60)
            continue

        # Log the new states
        if state != prev_state:
            logger.info(f"State changed! New state: {state}")

            try:
                state_float = float(state)
            except ValueError:
                logger.warning("Failed to convert state to float. Skipping iteration.")
                time.sleep(60)
                continue

            # Calculate voltage from state
            input_val = round(state_float)
            voltage = (input_val / 100) * 1680 + 4200
            voltage = round(voltage)

            if 20 <= input_val <= 90:
                try:
                    # Call the main function to send an update to the inverter for state1
                    modbus = get_inverter_values(ip_address, serial_number)

                    # Read the current value from the inverter
                    read = modbus.read_holding_registers(register_addr=262, quantity=1)
                    logger.debug(f"Current voltage on the inverter: {read[0]}")

                    # If the current value matches the desired value, skip the write
                    if read[0] == voltage:
                        logger.info(f"Skipping write, same value ({read[0]} voltage)")
                        prev_state = state
                    # Otherwise, write the new value
                    else:
                        write = update_inverter_register(modbus, register_addr=262, new_value=voltage)
                        if write == 1:
                            logger.info(f"Write to the inverter successful, new voltage: {voltage}")
                            prev_state = state
                        else:
                            logger.warning("Write to the inverter failed!")
                except Exception as e:
                    logger.error(f"Error interacting with inverter: {e}")

        try:
            state2_float = float(state2)
        except ValueError:
            logger.warning("Failed to convert state2 to float. Skipping iteration.")
            time.sleep(60)
            continue

        state2_int = int(state2_float)  # Convert state2 to integer

        if state2_int != prev_state2:
            logger.info(f"State2 changed! New state: {state2_int} / {prev_state2}")

            if 0 <= state2_int <= 40:
                try:
                    # Call the main function to send an update to the inverter for state2
                    modbus = get_inverter_values(ip_address, serial_number)

                    # Read the current value from the inverter
                    read = modbus.read_holding_registers(register_addr=210, quantity=1)

                    # If the current value matches the desired value, skip the write
                    if read[0] == state2_int:
                        logger.info(f"Skipping write, same value ({read[0]} amps {state2_int})")
                        prev_state2 = state2_int
                    # Otherwise, write the new value
                    else:
                        write = update_inverter_register(modbus, register_addr=210, new_value=state2_int)
                        if write == 1:
                            logger.info(f"Write to the inverter successful, new amp now: {state2_int}")
                            prev_state2 = state2_int
                        else:
                            logger.warning("Write to the inverter failed!")
                except Exception as e:
                    logger.error(f"Error interacting with inverter: {e}")

        # Pause for 1 minute
        time.sleep(60)

if __name__ == "__main__":
    main()
