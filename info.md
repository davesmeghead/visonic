[![](https://img.shields.io/github/release/davesmeghead/visonic/all.svg?style=for-the-badge)](https://github.com/davesmeghead/visonic/releases) 
[![](https://img.shields.io/badge/MAINTAINER-%40Davesmeghead-green?style=for-the-badge)](https://github.com/Davesmeghead)
[![Buy me a coffee][buymeacoffee-shield]][buymeacoffee]

[buymeacoffee]: https://www.buymeacoffee.com/davesmeghead
[buymeacoffee-shield]: https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png

![installation_badge](https://img.shields.io/badge/dynamic/json?style=for-the-badge?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.visonic.total)
[![Validated with HACS](https://github.com/davesmeghead/visonic/actions/workflows/validate.yaml/badge.svg)](https://github.com/davesmeghead/visonic/actions/workflows/validate.yaml)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/custom-components/hacs)

# Visonic Alarm Panel for Home Assistant

This is a *custom integration* for [Home Assistant](https://www.home-assistant.io/).

UPDATE: now includes a __Cloud__ connection to use in combination with your Visonic Go app

## Introduction
This is a custom integration to allow the control of a Visonic alarm system. Visonic produce a series of Alarm Systems and this integration is compatible with the following models:
- PowerMax+ (plus), PowerMax Express, PowerMax Pro , PowerMax Pro Plus, PowerMax Complete and PowerMax Complete Plus
- PowerMaster-10, PowerMaster-30 and PowerMaster-33
- PowerMaster-360 and PowerMaster-360R in a limited way

Remember to check out the Wiki-section, this contains all the documentation [Wiki Home](https://github.com/davesmeghead/visonic/wiki)

### Direct Connection
For PowerMax and PowerMaster Panels, a __"Direct"__ wired/wifi connection using:
  - Direct Ethernet to a TCP Server device, using IP address and port number (that could be an ESP32 device using ESPHome)
  - Direct USB/Serial using a cable (to a COM port on windows or a /dev/ttyUSBx on linux for example)
  - Using an ESPHome serial_proxy (over Ethernet/Wifi).  Note that you must have the ESPHome integration installed and the ESP device registered. When the serial_proxy is available in Home Assistant it is listed as a serial device.

This Home Assistant Integration allows you to:
- Control the alarm panel to arm and disarm,
- Bypass/Arm individual sensors,
- Use the various sensors as devices and entities,
- Use the X10 devices (on supported panel types).
- On PowerMaster panels, trigger the Siren, Panic Alarm and Fire Emergency

### Visonic Cloud Uplink (PowerLink 3.1 emulation)

For PowerMaster panels on a __"Direct"__ ethernet connection, the integration can stand in for a PowerLink 3.1 module, so the Visonic cloud and the Visonic Go app see the panel online. It is off by default. Turn it on in the integration's options ("Enable Visonic cloud uplink (PowerLink emulation)") and enter the 6 hex digit panel id.

- It opens one more TCP connection to the same serial bridge (ESP32 stream_server). These bridges accept only a few clients, so make sure one is free.
- It talks to `visonic.tycomonitor.com:5001` by default, relays the cloud's requests to the panel and backs off while Home Assistant downloads the panel settings.
- Options: allow the cloud to read the panel settings (default on), change settings (default __off__), arm and disarm (default __off__), acknowledge camera images (default on), keepalive, first message id, reconnect delays and reply windows. The message id is saved across restarts.
- Leave reading the panel settings on: the cloud reads them at the start of each session and closes the session when those requests go unanswered. Repeat reads within an hour are answered from the last real ones, so the panel is not put into download mode every few minutes.
- The cloud asks for a disconnect after each poll; that is normal, and the uplink reconnects 10 seconds later. After a real failure (no connection, no ACK, NAK, a close the cloud did not ask for) the reconnect delay doubles, up to 5 minutes by default.
- The cloud shows the panel online only while the module polls `https://<cloud host>:8443/scripts/update.php`, so the uplink also POSTs that JSON keep-alive every 5 to 60 seconds (as the cloud asks), even while the 5001 link is down or paused; the "Cloud uplink state" entity shows the last good one as `last_keepalive`.
- Optional SIA DC-09 AES encryption with a hex key (32 hex digits for AES-128; 48 or 64 also accepted). The frame format follows the standard, but it is untested with the Visonic receiver and only works if the receiver has the same key.
- Diagnostic entities on the panel device: "Cloud connected" and "Cloud uplink state".
- Stop any other PowerLink 3.1 bridge (and its relays) for the same panel before enabling this, or the cloud sees two modules.

### Cloud Connection

For PowerMaster Panels using a Powerlink 3.1 hardware module connected to your LAN, a connection to a __"Cloud"__ server that you have a login and password for. This integration operates in parallel with your Visonic Go app on your mobile phone.

The Home Assistant Integration, __"Cloud"__ connection is limited in its capabilities:

- Support for arming and disarming the panel
- Support for State based sensors only e.g. open/close
- PIR/motion detections are not supported, the entity is created but just for battery and tamper
- As it is a polled system (you set the poll time in the configuration) the sensor updates are slower
- Devices and Switches, including the PGM, are not included


## Configuration
The only way to setup this integration is by using the Integration page within Home Assistant. This integration does not support auto discovery.
This integration is supported by HACS, first install HACS and then find this integration in the HACS list.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=visonic)
