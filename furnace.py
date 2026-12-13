#!/usr/bin/python3

import pigpio  # https://abyz.me.uk/rpi/pigpio/index.html
import DHT     # Code included from DHT.py and pigpio library
import paho.mqtt.client as mqtt
import sys
import time
import yaml
import json
import uuid
import random
import glob
import os
import subprocess
import threading

"""
2 Command line arguments available:

  * {REQUIRED} Text Path pointing to the location of MYsecrets.yaml.
    The last Text argument (that is  != verbose or --verbose) found
        will be attempted to be used as the path.
    Default is /home/|user|/.ThermoPI/ThermoPI-Furnace/MYsecrets.yaml
        where you change |user| to your user name.
    If the path doesn't exist or is missing the program will crash.

  * {Optional} The word "verbose or --verbose" turns on verbose
        troubleshoot mode.
"""
try:
    MYs = {}
    argc = len(sys.argv) # get number of command line arguments
    verbose = False  # Set False as default quiet mode if no CL argument for it.

    if argc < 2:
        raise ValueError('Need to specify the path to MYsecrets.yaml')

    for i in range(1, argc): # ignore first argument which is command name
        if (sys.argv[i] == "verbose") or (sys.argv[i] == "--verbose"):
            verbose = True
        else:
            # Assume this is the path to the MYsecrets.yaml file (last one wins)
            with open(sys.argv[i], "r") as ymlfile:
                MYs = yaml.safe_load(ymlfile)

        if len(sys.argv[i]) < 7:
            raise ValueError('invalid argument {}'.format(sys.argv[i]))

except Exception as _e:
    print("Error reading MYsecrets.yaml file: " + str(_e))
    print("Need to specify the path to the MYsecrets.yaml as argument")
    print(" in startThermoPI.sh starting the venv and calling furnace.py")
    print(" similar to: /home/|user|/.ThermoPI/ThermoPI-Furnace/MYsecrets.yaml")
    sys.exit(1)

# Globals

# Initialize pigpio library
def pgioInit():
    global pi

    pi = pigpio.pi()
    if not pi.connected:
        exit(0)
    # Both heat-source relays are normally closed. Pull down and start released
    # so each appliance keeps its own control if this program is not running.
    for _pin in (PIN_CTL1, PIN_CTL2):
        pi.set_mode(_pin, pigpio.OUTPUT)
        pi.set_pull_up_down(_pin, pigpio.PUD_DOWN)
    setHeatSource(0, 'release_force')
    setHeatSource(1, 'release_force')
    setupStatusInputs()

# Reading one wire file
def read_temp_raw(_device_file):
    _f = open(_device_file, 'r')
    _lines = _f.readlines()
    _f.close()
    return _lines

# Pulling temp from one wire file.
# A sensor that never answers YES used to sit in this loop forever.
# The process stayed up, so systemd did not restart it and later sensors
# were never read. Give the conversion about 2 seconds, then let the
# caller skip this sensor and keep going.
def read_temp(_device_file):
    _deadline = time.time() + 2.0
    _lines = read_temp_raw(_device_file)
    while len(_lines) < 1 or _lines[0].strip()[-3:] != 'YES':
        if time.time() >= _deadline:
            raise ValueError('1-wire did not return YES within 2 seconds')
        time.sleep(0.2)
        _lines = read_temp_raw(_device_file)
    if len(_lines) < 2:
        raise ValueError('1-wire reading missing temperature line')
    _equals_pos = _lines[1].find('t=')
    if _equals_pos != -1:
        _temp_string = _lines[1][_equals_pos+2:]
        _temp_c = float(_temp_string) / 1000.0
        _temp_f = round((9.0/5.0 * _temp_c + 32.0), 1) # Conversion to F & round to .1
        return _temp_f, _temp_c

# Subroutine to look up DHT temp/humid sensors
def tempHumid():
    global pi
    global pgioInit
    global list
    global count
    global temp
    global humidity
    global verbose

    # Returned status from DHT.sensor.read():
    # 0 DHT_GOOD, 1 DHT_BAD_CHECKSUM, 2 DHT_BAD_DATA, 3 DHT_TIMEOUT
    _wStatus = ("DHT_GOOD:0", "DHT_BAD_CHECKSUM:1", "DHT_BAD_DATA:2", "DHT_TIMEOUT:3")
    _status = None
    _tempC = None
    _humidityI = None
    _d = None

    try:
        # A bad reading used to raise immediately, so the 5 tries never happened
        # and pigpio was restarted on the first glitch. Keep trying, and only
        # restart pigpio after all 5 attempts fail.
        for _l in range(1, 6):
            _sensor = None
            try:
                # list[count] is the GPIO number for the DHT sensor.
                # Remove the pullup/down resistor to get a clean reading.
                pi.set_pull_up_down(list[count], pigpio.PUD_OFF)
                time.sleep(0.5)  # Short delay to allow the sensor to settle
                # Each DHT.sensor() registers a pigpio callback. Cancel it
                # before the next try, or callbacks pile up for the life of
                # the process and later reads start failing.
                _sensor = DHT.sensor(pi, list[count])
                _d = _sensor.read()
                _status = _d[2]
                _tempC = _d[3]
                _humidityI = _d[4]
                _bad = (
                    _status != 0
                    or _humidityI is None
                    or _humidityI > 100.0
                    or _tempC is None
                    or _tempC > 150.0
                    or _tempC < 4.44
                )
                if not _bad:
                    break
                print('DHT attempt {0} of 5 rejected, status {1} temp {2} humidity {3}'.format(
                    _l, _wStatus[_status], _tempC, _humidityI))
            except Exception as _e:
                print('DHT attempt {0} of 5 failed: {1}'.format(_l, _e))
            finally:
                if _sensor is not None:
                    _sensor.cancel()
            if _l < 5:
                time.sleep(1.5)
        else:
            raise ValueError('Status error or Bad Value')

        temp = round((9.0/5.0 * _tempC + 32.0), 1)  # Conversion to F & round to .1
        humidity = round(_humidityI, 1)

        if verbose: # Troubleshooting print
            print("{:.3f} {:2d} {} {:3.1f} F {:3.1f} %".format(_d[0], _d[1], _wStatus[_d[2]], temp, humidity))

    except Exception as _e:
        # All 5 tries failed. Restart pigpio and skip this reading.
        # pgioInit() releases both heat-source relays, so a failed DHT
        # still clears a hold-off from Home Assistant.
        print('DHT reading error: ' + str(_e))
        _status_name = _status
        if isinstance(_status, int) and 0 <= _status < len(_wStatus):
            _status_name = _wStatus[_status]
        print('Status: {0} Bad Reading {1} {2}'.format(_status_name, _tempC, _humidityI))
        pi.stop()
        pgioInit()  # Re-initialize pigpio to clear any issues with the DHT reading
        time.sleep(1.5)  # Short delay before trying again
        pass
    # Skip to the next reading if a valid measurement couldn't be taken.
    # This might happen if the CPU is under a load and the sensor
    # can't be reliably read (timing is critical to read the sensor).

"""
Subroutine look up 1 Wire temp(s)
    Requires 1 Wire interface to be enabled on Raspberry Pi (see readme) &
        https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#enabling-1-wire
    Code derived from the pigpio library examples and
        https://randomnerdtutorials.com/raspberry-pi-ds18b20-python/
"""
def W1():
    global temp
    global list
    global count
    global verbose

    _tC = 0.0
    _tF = 0.0
    _id = str(list[count])

    os.system('modprobe w1-gpio')
    os.system('modprobe w1-therm')

    # Build sensor path
    _base_dir = '/sys/bus/w1/devices/'
    _device_folder = glob.glob(_base_dir + _id)[0]
    _device_file = _device_folder + '/w1_slave'

    try:
        _tup = read_temp(_device_file)
        _tF = _tup[0]
        _tC = _tup[1]

        # Test the result.  Make sure it is reasonable and not a glitch.
        if _tC is None or _tC > 120.0 or _tC < 4.44:
            raise ValueError('Bad Value')
        
        # Conversion to F & round to .1
        _tF = round((9.0/5.0 * _tC + 32.0), 1)  # Convert & Round to .1
        if verbose: # Troubleshooting print
            print('1-Wire {0}: {1:0.1f} F'.format(_id, _tF))

        # Done
        temp = _tF

    except Exception as _e:
        # Errors happen fairly often, just try again
        print('1 Wire reading error: ' + str(_e.args[0]))
        print('Device Folder: {0}'.format(_device_folder))
        print('Bad reading 1-Wire {0}: {1:0.1f} F'.format(_id, _tC))
        pass

# Subroutine look up thermocouple temps
def thermocouple():
    global temp
    global pi
    global list
    global count
    global verbose

    _tF = 0.0
    _tC = 0.0

    # Check the thermocouple(s) on the Serial links.
    _sensor = pi.spi_open(list[count], 1000000, 0)
    _c, _d = pi.spi_read(_sensor, 2)
    pi.spi_close(_sensor)

    if _c == 2:
        _word = (_d[0] << 8) | _d[1]
        if (_word & 0x8006) == 0:  # Bits 15, 2, and 1 should be zero.
            _tC = (_word >> 3)/4.0

            # Test the result
            if _tC is None or _tC > 1500.0 or _tC < 4.44:
                return

            _tF = round((9.0/5.0 * _tC + 32.0), 1) # Conversion to F & round to .1

            if verbose: # Troubleshooting print
                print("Thermocouple Temp: {:.2f} F".format(_tF))
        else:
            print('bad reading {:b}'.format(_word))
            print("Thermocouple Temp: {:.2f} F".format(_tC))
            return
        # Done
        temp = _tF

# Drive one heat-source relay.
# _source 0 is the pellet stove (PIN_CTL1). _source 1 is the other heat (PIN_CTL2).
# _action is 'release', 'control', or 'release_force'.
#   release       GPIO 0. The appliance keeps its own control. NC relay is closed.
#   control       GPIO 1. This Pi holds that heat source off.
#   release_force GPIO 0 and publishes the release word so Home Assistant shows off.
# MQTT is not a safety cutoff. Keep a separate hardware limit for each source.
def setHeatSource(_source, _action):
    global pi
    global client

    _pins = (PIN_CTL1, PIN_CTL2)
    _topics = (CTL1_STATE, CTL2_STATE)
    _names = ('source1', 'source2')
    if _source not in (0, 1) or _action not in ('release', 'control', 'release_force'):
        print('==> ignored heat command source={0} action={1}'.format(_source, _action))
        return

    _pin = _pins[_source]
    _name = _names[_source]
    _level = 1 if _action == 'control' else 0
    _write_rc = pi.write(_pin, _level)
    _read = pi.read(_pin)
    if _write_rc != 0 or _read != _level:
        print('==> GPIO {0} {1} write failed: requested {2}, rc={3}, read={4}'.format(
            _pin, _name, _level, _write_rc, _read))
    else:
        print('==> GPIO {0} {1} set to {2} ({3})'.format(_pin, _name, _read, _action))

    if _action != 'release_force':
        return

    # Publish after the pin write so HA reports the level just written.
    _word = _name + '_release'
    (_pub_rc, _mid) = client.publish(_topics[_source], _word, 1, False)
    if _pub_rc == mqtt.MQTT_ERR_SUCCESS:
        print('==> HA {0} state set to {1}'.format(_name, _word))
    elif _pub_rc == mqtt.MQTT_ERR_NO_CONN:
        # QoS 1 keeps this message queued; paho sends it after connect.
        print('==> HA {0} state {1} queued until MQTT connects'.format(_name, _word))
    else:
        print('==> HA {0} publish failed, result {1}: {2}'.format(
            _name, _pub_rc, mqtt.error_string(_pub_rc)))

# Subroutine to send results to MQTT
def mqttSend():
    global temp
    global humidity
    global client
    global count
    global state_topic
    global verbose
    global LWT

    if temp == 0.0:
        return

    try:
        _payloadOut = {
            "temperature": temp,
            "humidity": humidity}
        _OutState = state_topic[count]

        (_result1,mid) = client.publish(_OutState, json.dumps(_payloadOut), 1, True)

        if verbose: # Troubleshooting print
            _currentdate = time.strftime('%Y-%m-%d %H:%M:%S')
            print('Updating {0} {1}'.format(_OutState,json.dumps(_payloadOut) ) )
            print('Date Time:   {0}'.format(_currentdate))
            print('MQTT Update result {0}'.format(_result1))

        # paho returns 0 when the publish was accepted. 1 is only MQTT_ERR_NOMEM.
        # A dropped connection returns MQTT_ERR_NO_CONN (4) and must reconnect too.
        if _result1 != mqtt.MQTT_ERR_SUCCESS:
            raise ValueError(
                'MQTT publish failed with result {0}: {1}'.format(
                    _result1, mqtt.error_string(_result1)))


    except Exception as _e:
        # Error appending data, most likely because credentials are stale.
        #  disconnect and re-connect...
        print('MQTT error, trying re-connect: ' + str(_e))
        client.loop_stop()
        client.unsubscribe(CTL1_STATE)
        client.unsubscribe(CTL2_STATE)
        time.sleep(2)
        client.publish(LWT, 'Offline', 1, True)
        client.disconnect()
        time.sleep(2)
        mqttConnect()
        pass

# Called on the first connect and on every automatic reconnect.
# paho-mqtt 1.6 defaults clean_session to True, and loop_start() reconnects
# without resending subscriptions. Subscribe here or pellet commands stop
# while sensor publishes continue.
def on_connect(_client, _userdata, _flags, _rc):
    global state_topic

    if _rc != 0:
        print('MQTT connect failed, result {0}: {1}'.format(
            _rc, mqtt.connack_string(_rc)))
        return

    _session = 0
    if isinstance(_flags, dict):
        _session = _flags.get('session present', 0)
    print('MQTT connected, session present={0}'.format(_session))

    for _topic in (CTL1_STATE, CTL2_STATE):
        (_sub_rc, _mid) = _client.subscribe(_topic, 2)
        if _sub_rc != mqtt.MQTT_ERR_SUCCESS:
            print('MQTT subscribe failed for {0}, result {1}: {2}'.format(
                _topic, _sub_rc, mqtt.error_string(_sub_rc)))
        else:
            print('MQTT subscribing to {0} qos 2, mid {1}'.format(_topic, _mid))
    # Publish the current status so Home Assistant has a value before the first change.
    publishStatus(True)

def on_subscribe(_client, _userdata, _mid, _granted_qos):
    _rejected = [q for q in _granted_qos if q not in (0, 1, 2)]
    if _rejected:
        print('==> MQTT subscribe rejected, mid={0} granted_qos={1}'.format(
            _mid, _granted_qos))
    else:
        print('==> MQTT subscribe acknowledged, mid={0} granted_qos={1}'.format(
            _mid, _granted_qos))

def on_disconnect(_client, _userdata, _rc):
    if _rc == 0:
        print('MQTT disconnected.')
    else:
        print('MQTT connection lost, result {0}: {1}. Will resubscribe on reconnect.'.format(
            _rc, mqtt.error_string(_rc)))

# Subroutine to connect to MQTT
#  Thanks to help from http://www.steves-internet-guide.com/into-mqtt-python-client/
def mqttConnect():
    global client
    global state_topic
    global HOST
    global PORT
    global USER
    global PWD
    global LWT
    global CONFIGH_TH1
    global CONFIGT_TH1
    global CONFIGH_TH2
    global CONFIGT_TH2
    global CONFIG_W13
    global CONFIG_W14
    global CONFIG_TC5
    global CONFIG_TC6
    global CONFIG_CTL1
    global CONFIG_CTL2
    global payloadH_TH1config
    global payloadT_TH1config
    global payloadH_TH2config
    global payloadT_TH2config
    global payload_W13config
    global payload_W14config
    global payload_TC5config
    global payload_TC6config
    global payload_CTL1config
    global payload_CTL2config

    print('Connecting to MQTT on {0} {1}'.format(HOST,PORT))
    client.disable_logger()  # Saves wear on SD card Memory.  Remove as needed for troubleshooting
    client.username_pw_set(USER, PWD) # deactivate if not needed
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_subscribe = on_subscribe
    client.on_message = on_message #attach function to callback
    client.connect(HOST, PORT, keepalive=60)
    client.loop_start()
    client.publish(LWT, "Online", 1, True)
    client.publish(CONFIGH_TH1, json.dumps(payloadH_TH1config), 1, True)
    client.publish(CONFIGT_TH1, json.dumps(payloadT_TH1config), 1, True)
    client.publish(CONFIGH_TH2, json.dumps(payloadH_TH2config), 1, True)
    client.publish(CONFIGT_TH2, json.dumps(payloadT_TH2config), 1, True)
    client.publish(CONFIG_W13, json.dumps(payload_W13config), 1, True)
    client.publish(CONFIG_W14, json.dumps(payload_W14config), 1, True)
    client.publish(CONFIG_TC5, json.dumps(payload_TC5config), 1, True)
    client.publish(CONFIG_TC6, json.dumps(payload_TC6config), 1, True)

    client.publish(CONFIG_CTL1, json.dumps(payload_CTL1config), 1, False)
    client.publish(CONFIG_CTL2, json.dumps(payload_CTL2config), 1, False)
    for _config, _payload in payload_STATUSconfig:
        client.publish(_config, json.dumps(_payload), 1, True)
    # Heat-source subscribe runs in on_connect, including after a reconnect.

# Words accepted on either heat-source state topic.
# source1 is the pellet relay. source2 is the other heat source.
# restart and reboot stop the program. A retained copy of those two is
# ignored so a saved message cannot reboot the Pi on every connect.
# Old numeric payloads 0, 1, and 10 are no longer commands.
_HEAT_COMMANDS = {
    'source1_release': (0, 'release'),
    'source1_control': (0, 'control'),
    'source1_release_force': (0, 'release_force'),
    'source2_release': (1, 'release'),
    'source2_control': (1, 'control'),
    'source2_release_force': (1, 'release_force'),
}

def readControlCommand(_payload, _retain):
    try:
        _text = _payload.decode('utf-8').strip().lower()
    except Exception:
        return ('bad', None)
    if _text in ('restart', 'reboot'):
        if _retain:
            return ('retained', _text)
        return ('process', _text)
    if _text in _HEAT_COMMANDS:
        return ('relay', _HEAT_COMMANDS[_text])
    return ('bad', _text)

# MQTT message callback & Write GPIO to disable/enable pellet feed
#  Thanks to help from http://www.steves-internet-guide.com/into-mqtt-python-client/
# This runs on the MQTT thread. It must not exit the process from here.
# A restart or reboot is only recorded. The main loop performs it.
def on_message(_client, _userdata, _message):
    global control_action
    _payload = _message.payload
    print('==> pellet command received: topic={0} payload={1} qos={2} retain={3}'.format(
        _message.topic, _payload, _message.qos, _message.retain))

    _kind, _value = readControlCommand(_payload, _message.retain)
    if _kind == 'retained':
        print('==> ignoring retained {0} command so it cannot repeat on connect'.format(_value))
        return
    if _kind == 'process':
        if control_action:
            print('==> {0} already pending, ignoring {1}'.format(control_action, _value))
            return
        control_action = _value
        print('==> {0} requested. Waiting for the sensor loop to stop.'.format(_value))
        return
    if _kind != 'relay':
        # Leave both relays unchanged when the word is not a known command.
        print('==> Subscriber error: payload is not a heat-source command, restart, or reboot')
        return

    setHeatSource(_value[0], _value[1])

# status1 through status4 report on or off. status5 reports high or low.
# A GPIO level of 1 is on or high. A level of 0 is off or low.
def statusValue(_index, _level):
    if _index == 4:
        return 'high' if _level == 1 else 'low'
    return 'on' if _level == 1 else 'off'

def readStatusWords():
    global status1
    global status2
    global status3
    global status4
    global status5

    _pins = (PIN_STATUS1, PIN_STATUS2, PIN_STATUS3, PIN_STATUS4, PIN_STATUS5)
    _words = []
    for _index, _pin in enumerate(_pins):
        _level = pi.read(_pin)
        if _level not in (0, 1):
            print('==> status{0} GPIO {1} read failed: {2}'.format(_index + 1, _pin, _level))
            return None
        _words.append(statusValue(_index, _level))
    status1, status2, status3, status4, status5 = _words
    return _words

def statusPayload():
    return {
        NAME_STATUS1: status1,
        NAME_STATUS2: status2,
        NAME_STATUS3: status3,
        NAME_STATUS4: status4,
        NAME_STATUS5: status5,
    }

# Publish one JSON object when any status input changes.
# _force is used at connect so Home Assistant gets the current values.
def publishStatus(_force=False):
    global status_sent
    global status_last_publish

    _words = readStatusWords()
    if _words is None:
        return
    if not _force and _words == status_sent:
        return
    # The name list is already used for the sensor pins, so do not call list().
    status_sent = _words[:]
    status_last_publish = time.time()
    _body = json.dumps(statusPayload())
    (_pub_rc, _mid) = client.publish(STATUS_STATE, _body, 1, True)
    if _pub_rc == mqtt.MQTT_ERR_SUCCESS or _pub_rc == mqtt.MQTT_ERR_NO_CONN:
        print('==> status {0}'.format(_body))
    else:
        print('==> status publish failed, result {0}: {1}'.format(
            _pub_rc, mqtt.error_string(_pub_rc)))

def armStatusTimer(_delay, _callback):
    global status_timer
    if status_timer is not None:
        status_timer.cancel()
    status_timer = threading.Timer(_delay, _callback)
    status_timer.daemon = True
    status_timer.start()

def considerStatus():
    # Read again at send time so a held message uses the pins as they are now.
    _words = readStatusWords()
    if _words is None or _words == status_sent:
        return
    _wait = STATUS_MIN_INTERVAL - (time.time() - status_last_publish)
    if _wait > 0:
        armStatusTimer(_wait, considerStatus)
        return
    publishStatus()

def onStatusEdge(_gpio, _level, _tick):
    if _level not in (0, 1):
        return
    # One second of quiet accepts the change. A later edge starts that wait over.
    # considerStatus then keeps status packets at least 3 seconds apart.
    armStatusTimer(STATUS_DEBOUNCE_SECONDS, considerStatus)

def setupStatusInputs():
    global status_callbacks

    _pins = (PIN_STATUS1, PIN_STATUS2, PIN_STATUS3, PIN_STATUS4, PIN_STATUS5)
    status_callbacks = []
    for _pin in _pins:
        pi.set_mode(_pin, pigpio.INPUT)
        pi.set_pull_up_down(_pin, pigpio.PUD_DOWN)
        status_callbacks.append(pi.callback(_pin, pigpio.EITHER_EDGE, onStatusEdge))

def cancelStatusCallbacks():
    global status_timer
    if status_timer is not None:
        status_timer.cancel()
        status_timer = None
    for _callback in status_callbacks:
        _callback.cancel()
    status_callbacks.clear()

# Stop MQTT and pigpio the same way Ctrl-C does.
# _reboot True also asks the Pi to reboot. The service account needs
# passwordless sudo for the reboot command. systemd Restart=always
# starts this script again about 10 seconds after it exits, including
# when a requested reboot is rejected.
def leaveProgram(_reboot):
    print('Closing MQTT.')
    setHeatSource(0, 'release_force')  # Startup and shutdown release both heat sources
    setHeatSource(1, 'release_force')
    cancelStatusCallbacks()
    time.sleep(.5)
    try:
        client.publish(LWT, 'Offline', 1, True)
        time.sleep(1)
        client.unsubscribe(CTL1_STATE)
        client.unsubscribe(CTL2_STATE)
        client.loop_stop()
        client.disconnect()
    except Exception as _e:
        print('MQTT close failed: {0}'.format(_e))
    try:
        pi.stop()  # Stop pigpio
    except Exception as _e:
        print('pigpio stop failed: {0}'.format(_e))
    if _reboot:
        print('Rebooting the Pi.')
        _rc = subprocess.call(['sudo', 'reboot'])
        print('reboot returned {0}. Exiting so systemd can restart the script if the Pi is still up.'.format(_rc))
    sys.exit(0)

# Sleep between sensors, but wake about once a second so restart or
# reboot does not wait for the whole LOOP delay.
def waitOrStop():
    _wait = float(LOOP)
    while _wait > 0:
        if control_action:
            return
        _step = 1.0 if _wait > 1.0 else _wait
        time.sleep(_step)
        _wait -= _step

# Read parameters from MYsecrets.yaml
LOOP = MYs["MAIN"]["LOOP"]
# Six sensors share one loop, so each sensor publishes every 6 * LOOP seconds.
# Keep the Home Assistant value for two of those gaps plus a minute. A fixed
# 400 seconds expires the sensor while it is still being read if LOOP is
# raised past about 65, and it also expires a sensor after one missed pass.
EXPIRE_AFTER = int(LOOP) * 12 + 60
HOST = MYs["MAIN"]["HOST"]
PORT = MYs["MAIN"]["PORT"]
USER = MYs["MAIN"]["USER"]
PWD = MYs["MAIN"]["PWD"]
AREA = MYs["MAIN"]["AREA"]
if verbose: # Troubleshooting print
    print("LOOP = %s" % LOOP)
    print("HOST = %s" % HOST)
    print("PORT = %s" % PORT)
    print("USER = %s" % USER)
    print("PWD = %s" % PWD)
    print("AREA = %s" % AREA)
    print("===============================")

# Pulling the unique MAC SN section address using uuid and getnode() function 
DEVICE_ID = (hex(uuid.getnode())[-6:]).upper()

TOPIC = "homeassistant/sensor/"
BSTOPIC = "homeassistant/binary_sensor/"

NAMED = MYs["MAIN"]["DEVICE_NAME"]
D_ID = DEVICE_ID + '_' + NAMED
LWT = TOPIC + D_ID + '/lwt'
if verbose: # Troubleshooting print
    print("DEVICE_ID = %s" % DEVICE_ID)
    print("TOPIC = %s" % TOPIC)
    print("BSTOPIC = %s" % BSTOPIC)
    print("NAMED = %s" % NAMED)
    print("D_ID = %s" % D_ID)
    print("LWT = %s" % LWT)
    print("===============================")

# Create MQTT client.
# paho-mqtt 1.6 uses clean_session=True when that argument is omitted, so the
# broker drops subscriptions on disconnect. on_connect subscribes again.
client_id = f'{D_ID}-mqtt-{random.randint(0, 1000)}'
client = mqtt.Client(client_id)
if verbose: # Troubleshooting print
    print("client_id = %s" % client_id)
    print("client = %s" % client)
    print("===============================")

PIN_TH1 = int(MYs["TEMP_HUMID"]["PIN_TH1"])
NAMEH_TH1 = MYs["TEMP_HUMID"]["NAMEH_TH1"]
H_TH1_ID =  DEVICE_ID + '_' + MYs["TEMP_HUMID"]["H_TH1_ID"]
CONFIGH_TH1 = TOPIC + H_TH1_ID + '/config'
TH1_STATE = TOPIC + H_TH1_ID + '/state'
if verbose: # Troubleshooting print
    print("PIN_TH1 = %s" % PIN_TH1)
    print("NAMEH_TH1 = %s" % NAMEH_TH1)
    print("H_TH1_ID = %s" % H_TH1_ID)
    print("CONFIGH_TH1 = %s" % CONFIGH_TH1)
    print("TH1_STATE = %s" % TH1_STATE)
    print("===============================")

NAMET_TH1 = MYs["TEMP_HUMID"]["NAMET_TH1"]
T_TH1_ID = DEVICE_ID + '_' + MYs["TEMP_HUMID"]["T_TH1_ID"]
CONFIGT_TH1 = TOPIC + T_TH1_ID + '/config'
if verbose: # Troubleshooting print
    print("NAMET_TH1 = %s" % NAMET_TH1)
    print("T_TH1_ID = %s" % T_TH1_ID)
    print("CONFIG_T_TH1 = %s" % CONFIGT_TH1)
    print("===============================")

PIN_TH2 = int(MYs["TEMP_HUMID"]["PIN_TH2"])
NAMEH_TH2 = MYs["TEMP_HUMID"]["NAMEH_TH2"]
H_TH2_ID =  DEVICE_ID + '_' + MYs["TEMP_HUMID"]["H_TH2_ID"]
CONFIGH_TH2 = TOPIC + H_TH2_ID + '/config'
TH2_STATE = TOPIC + H_TH2_ID + '/state'
if verbose: # Troubleshooting print
    print("PIN_TH2 = %s" % PIN_TH2)
    print("NAMEH_TH2 = %s" % NAMEH_TH2)
    print("H_TH2_ID = %s" % H_TH2_ID)
    print("CONFIGH_TH2 = %s" % CONFIGH_TH2)
    print("TH2_STATE = %s" % TH2_STATE)
    print("===============================")

NAMET_TH2 = MYs["TEMP_HUMID"]["NAMET_TH2"]
T_TH2_ID = DEVICE_ID + '_' + MYs["TEMP_HUMID"]["T_TH2_ID"]
CONFIGT_TH2 = TOPIC + T_TH2_ID + '/config'
if verbose: # Troubleshooting print
    print("NAMET_TH2 = %s" % NAMET_TH2)
    print("T_TH2_ID = %s" % T_TH2_ID)
    print("CONFIG_T_TH2 = %s" % CONFIGT_TH2)
    print("===============================")

ADDR_W13 = MYs["W1"]["ADDR_W13"]
NAME_W13 = MYs["W1"]["NAME_W13"]
W13_ID =  DEVICE_ID + '_' + MYs["W1"]["W13_ID"]
CONFIG_W13 = TOPIC + W13_ID + '/config'
W13_STATE = TOPIC + W13_ID + '/state'
if verbose: # Troubleshooting print
    print("ADDR_W13 = %s" % ADDR_W13)
    print("NAME_W13 = %s" % NAME_W13)
    print("W13_ID = %s" % W13_ID)
    print("CONFIG_W13 = %s" % CONFIG_W13)
    print("W13_STATE = %s" % W13_STATE)
    print("===============================")

ADDR_W14 = MYs["W1"]["ADDR_W14"]
NAME_W14 = MYs["W1"]["NAME_W14"]
W14_ID =  DEVICE_ID + '_' + MYs["W1"]["W14_ID"]
CONFIG_W14 = TOPIC + W14_ID + '/config'
W14_STATE = TOPIC + W14_ID + '/state'
if verbose: # Troubleshooting print
    print("ADDR_W14 = %s" % ADDR_W14)
    print("NAME_W14 = %s" % NAME_W14)
    print("W14_ID = %s" % W14_ID)
    print("CONFIG_W14 = %s" % CONFIG_W14)
    print("W14_STATE = %s" % W14_STATE)
    print("===============================")

SEN_TC5 = int(MYs["THERMOCOUPLE"]["SEN_TC5"])
NAME_TC5 = MYs["THERMOCOUPLE"]["NAME_TC5"]
TC5_ID =  DEVICE_ID + '_' + MYs["THERMOCOUPLE"]["TC5_ID"]
CONFIG_TC5 = TOPIC + TC5_ID + '/config'
TC5_STATE = TOPIC + TC5_ID + '/state'
if verbose: # Troubleshooting print
    print("SEN_TC5 = %s" % NAME_TC5)
    print("NAME_TC5 = %s" % NAME_TC5)
    print("TC5_ID = %s" % TC5_ID)
    print("CONFIG_TC5 = %s" % CONFIG_TC5)
    print("TC5_STATE = %s" % TC5_STATE)
    print("===============================")

SEN_TC6 = int(MYs["THERMOCOUPLE"]["SEN_TC6"])
NAME_TC6 = MYs["THERMOCOUPLE"]["NAME_TC6"]
TC6_ID =  DEVICE_ID + '_' + MYs["THERMOCOUPLE"]["TC6_ID"]
CONFIG_TC6 = TOPIC + TC6_ID + '/config'
TC6_STATE = TOPIC + TC6_ID + '/state'
if verbose: # Troubleshooting print
    print("SEN_TC6 = %s" % NAME_TC6)
    print("NAME_TC6 = %s" % NAME_TC6)
    print("TC6_ID = %s" % TC6_ID)
    print("CONFIG_TC6 = %s" % CONFIG_TC6)
    print("TC6_STATE = %s" % TC6_STATE)
    print("===============================")

NAME_CTL1 = MYs["ON_OFF"]["NAME_CTL1"]
CTL1_ID = DEVICE_ID + '_' +  MYs["ON_OFF"]["CTL1_ID"]
PIN_CTL1 = int(MYs["ON_OFF"]["PIN_CTL1"])
CONFIG_CTL1 = BSTOPIC + CTL1_ID + '/config'
CTL1_STATE = BSTOPIC + CTL1_ID + '/state'
NAME_CTL2 = MYs["ON_OFF"]["NAME_CTL2"]
CTL2_ID = DEVICE_ID + '_' +  MYs["ON_OFF"]["CTL2_ID"]
PIN_CTL2 = int(MYs["ON_OFF"]["PIN_CTL2"])
CONFIG_CTL2 = BSTOPIC + CTL2_ID + '/config'
CTL2_STATE = BSTOPIC + CTL2_ID + '/state'
NAME_STATUS1 = MYs["STATUS"]["NAME_STATUS1"]
PIN_STATUS1 = int(MYs["STATUS"]["PIN_STATUS1"])
NAME_STATUS2 = MYs["STATUS"]["NAME_STATUS2"]
PIN_STATUS2 = int(MYs["STATUS"]["PIN_STATUS2"])
NAME_STATUS3 = MYs["STATUS"]["NAME_STATUS3"]
PIN_STATUS3 = int(MYs["STATUS"]["PIN_STATUS3"])
NAME_STATUS4 = MYs["STATUS"]["NAME_STATUS4"]
PIN_STATUS4 = int(MYs["STATUS"]["PIN_STATUS4"])
NAME_STATUS5 = MYs["STATUS"]["NAME_STATUS5"]
PIN_STATUS5 = int(MYs["STATUS"]["PIN_STATUS5"])
STATUS_STATE = TOPIC + DEVICE_ID + '_status/state'
status1 = 'off'
status2 = 'off'
status3 = 'off'
status4 = 'off'
status5 = 'low'
status_sent = None
status_callbacks = []
status_timer = None
status_last_publish = 0.0
# A new level must stay put this long before it counts as a change.
STATUS_DEBOUNCE_SECONDS = 1.0
# Change-driven status MQTT messages are sent no closer together than this.
STATUS_MIN_INTERVAL = 3.0
if verbose: # Troubleshooting print
    print("NAME_CTL1 = %s" % NAME_CTL1)
    print("CTL1_ID = %s" % CTL1_ID)
    print("PIN_CTL1 = %s" % PIN_CTL1)
    print("CONFIG_CTL1 = %s" % CONFIG_CTL1)
    print("CTL1_STATE = %s" % CTL1_STATE)
    print("NAME_CTL2 = %s" % NAME_CTL2)
    print("CTL2_ID = %s" % CTL2_ID)
    print("PIN_CTL2 = %s" % PIN_CTL2)
    print("CONFIG_CTL2 = %s" % CONFIG_CTL2)
    print("CTL2_STATE = %s" % CTL2_STATE)
    print("NAME_STATUS1 = %s PIN_STATUS1 = %s" % (NAME_STATUS1, PIN_STATUS1))
    print("NAME_STATUS2 = %s PIN_STATUS2 = %s" % (NAME_STATUS2, PIN_STATUS2))
    print("NAME_STATUS3 = %s PIN_STATUS3 = %s" % (NAME_STATUS3, PIN_STATUS3))
    print("NAME_STATUS4 = %s PIN_STATUS4 = %s" % (NAME_STATUS4, PIN_STATUS4))
    print("NAME_STATUS5 = %s PIN_STATUS5 = %s" % (NAME_STATUS5, PIN_STATUS5))
    print("STATUS_STATE = %s" % STATUS_STATE)
    print("===============================")

# These are the GPIO's / SP ports / s/ns used for the temp/humid sensors.
list = [PIN_CTL1, PIN_TH1, PIN_TH2, ADDR_W13, ADDR_W14, SEN_TC5, SEN_TC6, 999, 999 ]
# These are the STATE Topics
state_topic = [CTL1_STATE, TH1_STATE, TH2_STATE, W13_STATE, W14_STATE, TC5_STATE, TC6_STATE, "", "" ]
if verbose: # Troubleshooting print
    print("list = %s" % list)
    print()
    print("state_topic = %s" % state_topic)
    print("===============================")

# Create the MQTT Discovery payloads
payloadH_TH1config = {
    "name": NAMEH_TH1,
    "stat_t": TH1_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": H_TH1_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas": "%",
    "dev_cla":"humidity",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.humidity }}"
}

payloadT_TH1config = {
    "name": NAMET_TH1,
    "stat_t": TH1_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": T_TH1_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payloadH_TH2config = {
    "name": NAMEH_TH2,
    "stat_t": TH2_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": H_TH2_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas": "%",
    "dev_cla":"humidity",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.humidity }}"
}

payloadT_TH2config = {
    "name": NAMET_TH2,
    "stat_t": TH2_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": T_TH2_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payload_W13config = {
    "name": NAME_W13,
    "stat_t": W13_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": W13_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payload_W14config = {
    "name": NAME_W14,
    "stat_t": W14_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": W14_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payload_TC5config = {
    "name": NAME_TC5,
    "stat_t": TC5_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": TC5_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payload_TC6config = {
    "name": NAME_TC6,
    "stat_t": TC6_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": TC6_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "unit_of_meas":"°F",
    "dev_cla":"temperature",
    "frc_upd": True,
    'exp_aft': EXPIRE_AFTER,
    "val_tpl": "{{ value_json.temperature }}"
}

payload_CTL1config = {
    "name": NAME_CTL1,
    "stat_t": CTL1_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": CTL1_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "payload_on": 'source1_control',
    "payload_off": 'source1_release',
    "frc_upd": False
}

payload_CTL2config = {
    "name": NAME_CTL2,
    "stat_t": CTL2_STATE,
    "avty_t": LWT,
    "pl_avail": "Online",
    "pl_not_avail": "Offline",
    "uniq_id": CTL2_ID,
    "dev": {
        "ids": [
        D_ID,
        DEVICE_ID
        ],
        "name": "ThermoPI Furnace",
        'sa': AREA,
        "mf": "SirGoodenough",
        "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
        "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
        "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
    },
    "payload_on": 'source2_control',
    "payload_off": 'source2_release',
    "frc_upd": False
}

# Five Home Assistant entities share one JSON state topic.
# status1-4 are binary sensors (on/off). status5 is Fan_Speed (low/high).
_status_names = (NAME_STATUS1, NAME_STATUS2, NAME_STATUS3, NAME_STATUS4, NAME_STATUS5)
payload_STATUSconfig = []
for _index, _name in enumerate(_status_names):
    _fan = _index == 4
    _base = TOPIC if _fan else BSTOPIC
    _config = _base + DEVICE_ID + '_status{0}/config'.format(_index + 1)
    _payload = {
        "name": _name,
        "stat_t": STATUS_STATE,
        "avty_t": LWT,
        "pl_avail": "Online",
        "pl_not_avail": "Offline",
        "uniq_id": DEVICE_ID + '_status{0}'.format(_index + 1),
        "dev": {
            "ids": [
            D_ID,
            DEVICE_ID
            ],
            "name": "ThermoPI Furnace",
            'sa': AREA,
            "mf": "SirGoodenough",
            "mdl": "HomeAssistant Discovery for ThermoPI Furnace",
            "sw": "https://github.com/SirGoodenough/ThermoPI-Furnace",
            "cu": "https://github.com/SirGoodenough/ThermoPI-Furnace/blob/main/README.md"
        },
        "val_tpl": "{{ value_json['" + _name + "'] }}",
        "frc_upd": True
    }
    if not _fan:
        _payload["payload_on"] = "on"
        _payload["payload_off"] = "off"
    payload_STATUSconfig.append((_config, _payload))

# Log Message to start
print('Logging {0} sensor measurements every {1} seconds.'.format(D_ID, LOOP))
print('Home Assistant expires a sensor after {0} seconds.'.format(EXPIRE_AFTER))
print('Press Ctrl-C to quit.')

# set initial temp/humid values
temp = 0.0
humidity = 0.0

count = 0 # set loop counter
control_action = None  # 'restart' or 'reboot' when MQTT asks the main loop to stop

pgioInit() # Initialize pigpio library

mqttConnect() # Connect to MQTT and publish the discovery messages for HA, then subscribe to the pellet feed control topic.

# Main loop reading and sending data
try:
    count = 0
    while count < 7:
        if control_action:
            break
        if count > 5:  # Reset the loop
            count = 0
        count += 1
        if verbose: # Troubleshooting print
            print('Updating loop %s.' % count)
        temp = 0.0
        humidity = 0.0

        if count > 4:
            thermocouple()
        elif count > 2:
            W1()
        else:
            tempHumid()
        mqttSend()
        # count 6 is the last sensor in a full pass. Send status even if
        # none of the inputs changed. Changes still publish on their own.
        if count == 6:
            publishStatus(True)
        waitOrStop()

except KeyboardInterrupt:
    print(' Keyboard Interrupt. Closing MQTT.')
    leaveProgram(False)

if control_action == 'reboot':
    print('MQTT reboot requested.')
    leaveProgram(True)
if control_action == 'restart':
    print('MQTT restart requested. systemd will start the script again.')
    leaveProgram(False)

'''
<<<===============================<<<
 MAX6675.py
 2016-05-02
 Public Domain
>>>===============================>>>
This script reads the temperature of a type K thermocouple
connected to a MAX6675 SPI chip.

Type K thermocouples are made of chromel (+ve) and alumel (-ve)
and are the commonest general purpose thermocouple with a
sensitivity of approximately 41 uV/C.

The MAX6675 returns a 12-bit reading in the range 0 - 4095 with
the units as 0.25 degrees centigrade.  So the reported
temperature range is 0 - 1023.75 C.

Accuracy is about +/- 2 C between 0 - 700 C and +/- 5 C
between 700 - 1000 C.

The MAX6675 returns 16 bits as follows

F   E   D   C   B   A   9   8   7   6   5   4   3   2   1   0
0  B11 B10  B9  B8  B7  B6  B5  B4  B3  B2  B1  B0  0   0   X

The reading is in B11 (most significant bit) to B0.

The conversion time is 0.22 seconds.  If you try to read more
often the sensor will always return the last read value.

    # pi.spi_open(0, 1000000, 0)   # CE0, 1Mbps, main SPI
    # pi.spi_open(1, 1000000, 0)   # CE1, 1Mbps, main SPI
    # pi.spi_open(0, 1000000, 256) # CE0, 1Mbps, auxiliary SPI
    # pi.spi_open(1, 1000000, 256) # CE1, 1Mbps, auxiliary SPI
    # pi.spi_open(2, 1000000, 256) # CE2, 1Mbps, auxiliary SPI
'''