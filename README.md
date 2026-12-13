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
    * Power the Pi through USB cable
    * Servo rail can be powered from the internal 5V buck through an eFuse (~5.75A current limit, auto-retry)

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

* **Accelerometer / Gyro:**
    * ICM42605

* **Magnetometer:**
    * MMC5983MA

* **Barometer:**
    * SPA06-003

* **PWM:**
    * PCA9685

* **ADC:**
    * ADS1115

* **CAN:**
    * MCP2515 + MCP2562

* **RS485:**
    * SP3485EN


* **Connectivity:**
    - 16x PWM outputting channels
    - CAN
    - RS485
    - GPS connector (UART)
    - Telemetry connector (UART)
    - External I2C bus connector (Note: conflicts with CSI camera)
    - RC input port (SBUS/i-BUS UART)
    - 3x ADC channels range 0~5V
    - 2*8 2.54mm unused GPIO connector

    - Direct accessible from RPi:

      - 4x USB connector
      - CSI connector(Note: conflict with external I2C bus)
      - ...

<br><br><br>

## Changes

### rc5
* add (optional) piezo speaker
* add RGB LED
* more efficient TPS56A37 10A synchronous DCDC buck converter
* use ICM-42605 IMU
* use 
* add CAN interface
* add RS485 transceiver
* add I2C expander to Power board
* move Vref to Power board
* use jumpers for config, not switches
* jumper for V_batt -> ADC to optionally free input for other analog stuff
* add shift register to SPI0


## TODO
* use KiCAD design variants? (one for CMx, one for beagleboard, etc.)
