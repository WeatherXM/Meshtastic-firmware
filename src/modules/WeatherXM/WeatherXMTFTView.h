#pragma once

#include "configuration.h"

#if HAS_TFT && (defined(WG1200) || defined(HAS_WEATHERXM)) && !MESHTASTIC_EXCLUDE_WEATHERXM

class WeatherXMTFTView
{
  public:
    static void init();
    static void show();
    static void update();
#ifdef WG1200_QEMU
    // QEMU only: scrolls the weather panel for the scene director (wg1200_qemu.cpp).
    static void qemuScrollTo(int32_t y);
#endif

  private:
    static void createUI();
    static void updateTelemetryUI();
};

#endif
