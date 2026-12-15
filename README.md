# UNTESTED YET! (preliminary release only)

<p align="center">
  <img src="https://raw.githubusercontent.com/heeplr/pilotpi/refs/heads/master/assets/logo.svg" alt="PilotPi" width="50%">
</p>

## KiCAD files for PilotPi - &emsp;&emsp;&emsp;&emsp;&emsp;&emsp;&emsp;&emsp;&emsp;&emsp; [![KiCAD ERC/DRC](https://github.com/heeplr/pilotpi/actions/workflows/kicad-erc-drc.yml/badge.svg)](https://github.com/heeplr/pilotpi/actions/workflows/kicad-erc-drc.yml)
a RaspberryPi HAT for vehicle control using ardupilot based on [@SalimTerryLi/PilotPi_PCB](https://github.com/SalimTerryLi/PilotPi_PCB)

<br>

<img src="https://raw.githubusercontent.com/heeplr/pilotpi/refs/heads/master/power/preview/power-render.jpg" alt="Power HAT rendering" width="90%">
<img src="https://raw.githubusercontent.com/heeplr/pilotpi/refs/heads/master/power/preview/power-render-bottom.jpg" alt="Power HAT rendering" width="90%">

### [Power PCB & Schematics](/power)

<img src="https://raw.githubusercontent.com/heeplr/pilotpi/refs/heads/master/sensors/preview/sensors-render.jpg" alt="Sensors HAT rendering" width="90%">
<img src="https://raw.githubusercontent.com/heeplr/pilotpi/refs/heads/master/sensors/preview/sensors-render-bottom.jpg" alt="Sensors HAT rendering" width="90%">

### [Sensors PCB & Schematics](/sensors)

<br><br><br>

## Features

* **Power:**
    * 3~6S battery with built-in voltage sensing (operating 7S is not supported, connecting 8S causes permanent damage).
    * Power the Pi through USB cable, battery or both
    * Servo rail can be powered from the internal 5V (current limited to ~5.75A)

* **Sensors:**
    * 2 IMUs (accelerometer + gyro): ICM-42670-P and BMI270
    * Magnetometer: MMC5983MA
    * Barometer: SPA06-003

* **Connectivity:**
    * 16 PWM outputs (PCA9685) on 3-pin servo headers
    * 8 extra outputs on solder pads (SIPO)
    * GPS port (UART + I2C for compass)
    * Telemetry port (UART with flow control)
    * CAN FD port (MCP2518FD + TCAN1044V), e.g. for DroneCAN
    * RS485 (screw terminal, shares its UART with the GPS port)
    * 4 external I2C ports (2 connectors, 2 solder pads) protected against 5V devices (supply 5V or 3.3V, selectable)
    * RC input: SBUS, iBUS, CRSF/ELRS (signal inversion selectable)
    * 4 analog inputs 0–5V (one of them can measure the battery voltage instead)
    * 2x8 pin header for Raspberry Pi GPIOs
    * JST-GH connectors

* **Extras:**
    * Activity LEDs on both UART ports and CAN
    * Power LED & power fault LED (lit on over- or undervoltage)
    * RGB status LED
    * piezo Buzzer
    * Boot mode switch (start the autopilot automatically or not)

* **Directly accessible on the Raspberry Pi:**
    * CSI camera cable slots (note: conflicts with the external I2C ports)

<br><br><br>


## Usage

> [!WARNING]
> **Battery fuse:** The board has no fuse of its own. Put a blade fuse (mini/ATM type, available at car parts shops) in the battery + wire that goes to the board, as close to the battery as possible:
>
> | Battery | Fuse |
> |---------|------|
> | 3S      | 10A  |
> | 4S      | 7.5A |
> | 5S      | 5A   |
> | 6S      | 5A   |
>
> Not sure or switching between packs? 10A works for all of them; the smaller fuses just protect a bit better.
> The wire between fuse and board must be at least as thick as the fuse needs (e.g. 20 AWG / 0.5 mm² for 10A).
> This fuse is only for the board. ESCs and motors don't draw power through it and need their own fuses.

> [!CAUTION]
> **ESC/BEC on the servo rail:** Bridge `JP_5V_PWM` → `JP_VCC_PWM` only if nothing else feeds the servo rail (`VCC_PWM`).
> If you plug an ESC with a BEC, or any other supply, into the PWM outputs while the bridge is in place, it back-feeds +5V and the Raspberry Pi through the eFuse and can damage them.
> If an ESC/external BEC powers the servos, leave `JP_5V_PWM`/`JP_VCC_PWM` open.


## Changes

### rc5

* remove cooling fan hole (blow sideways on passive cooler)
* use solder jumpers instead of switches for permanent configuration settings
* slot for RPi 5 camera cable

* **Power:**
  * input protection now also switches off on over- and undervoltage
  * more efficient 10A buck converter (TPS56A37 instead of XL4015)
  * separate low-noise 3.3V regulators to power peripherals
  * servo rail can be powered from the board, with a resettable electronic fuse
  * precision 5V reference for the analog inputs moved to the power board

* **Sensors:**
  * second IMU (BMI270)
  * new magnetometer (MMC5983MA instead of IST8310)
  * new barometer (SPA06-003 instead of MS5611)
  * **New interfaces:**
    * CAN FD (+ activity LEDs)
    * GPS port can be used as RS485 instead (via jumper)
    * a second external I2C port, 8 extra outputs
    * external I2C buffered, so 5V devices can be connected safely
  * **Connectors:**
    * JST-GH instead of Molex PicoBlade
  * **Analog inputs:**
    * 4 instead of 3 (the battery voltage input can be used as a normal input instead), more precise (0.1%) dividers
  * RC input now ESD protected
  * RGB status LED
  * buzzer
  * UART activity LEDs no longer loading the data lines

## TODO
* use KiCAD design variants? (one for CMx, one for beagleboard, various interface connector combinations etc.)
