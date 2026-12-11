#pragma once

/*
 * WeatherXM WG1200 under Espressif's ESP32-S3 QEMU (QEMU-ONLY, -DWG1200_QEMU).
 *
 * Implemented in src/platform/extra_variants/weatherxm_wg1200/wg1200_qemu.cpp, which is compiled
 * to nothing unless WG1200_QEMU is defined. See variants/esp32s3/weatherxm-wg1200/README.md.
 */

#ifdef WG1200_QEMU

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// True only inside qemu-system-xtensa -M esp32s3 (it stores "QEMU" in a SYSCON word that reads
// differently on silicon).
bool wg1200QemuDetected(void);

// Stops the boot with a message when this QEMU-only image runs on a real chip.
void wg1200QemuRequireEmulator(void);

// The virtual touch panel, as LGFX_WG1200_QEMU reads it.
bool wg1200QemuTouch(uint16_t *x, uint16_t *y);

// Starts the scene director. Called once from tftSetup(), before the TFT task runs.
void wg1200QemuUiInit(void);

#ifdef __cplusplus
}
#endif

#ifdef __cplusplus
#include <memory>

class RadioInterface;

// The radio of the emulated WG1200, in place of the SX1262. Called from initLoRa().
std::unique_ptr<RadioInterface> wg1200QemuCreateRadio();
#endif

#endif // WG1200_QEMU
