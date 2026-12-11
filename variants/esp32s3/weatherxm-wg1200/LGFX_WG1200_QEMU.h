#pragma once

/*
 * WeatherXM WG1200: LovyanGFX device for Espressif's ESP32-S3 QEMU (QEMU-ONLY).
 *
 * Used only by the `weatherxm-wg1200-tft-qemu` PlatformIO env (-DWG1200_QEMU), in place of
 * LGFX_WG1200.h. Hardware builds never include this file.
 *
 * Everything above the panel is the firmware's own code: LVGL, the Meshtastic device-ui
 * (MUI) views, WeatherXMTFTView and device-ui's LGFXDriver<> flush callback, which still calls
 * LovyanGFX pushImage(). Only the last step differs: instead of an ST7701 behind Bus_RGB / LCD_CAM
 * (which the emulator does not model), the 480x480 RGB565 frame buffer lives in the VRAM window of
 * QEMU's virtual panel `display.esp.rgb` (hw/display/esp_rgb.c), so the host can show it in a
 * window or save it with the monitor's `screendump`.
 *
 *   registers  0x21000000   version, window size, update area, content address, status, bpp
 *   VRAM       0x20000000   guest-visible, plain RAM (no cache in front of it)
 */

#ifdef __cplusplus
#if !defined(WG1200_QEMU)
#error "LGFX_WG1200_QEMU.h belongs to the QEMU-only weatherxm-wg1200-tft-qemu env (-DWG1200_QEMU)."
#endif
#if __has_include(<LovyanGFX.hpp>)

#define LGFX_USE_V1

#include <LovyanGFX.hpp>
#include <lgfx/v1/panel/Panel_FrameBufferBase.hpp>

#include "wg1200_qemu.h"

namespace wg1200qemu
{

struct RgbRegs {
    volatile uint32_t version;        // 0x00  [31:16] major, [15:0] minor
    volatile uint32_t win_size;       // 0x04  [31:16] width, [15:0] height
    volatile uint32_t update_from;    // 0x08  [31:16] x,     [15:0] y  (inclusive)
    volatile uint32_t update_to;      // 0x0c  [31:16] x,     [15:0] y  (exclusive)
    volatile uint32_t update_content; // 0x10  guest address of the pixel data
    volatile uint32_t update_status;  // 0x14  bit0 ENA: copy on the next host refresh, then cleared
    volatile uint32_t bpp;            // 0x18  16 (RGB565) or 32 (XRGB8888)
};

static constexpr uintptr_t RGB_REG_BASE = 0x21000000u;
static constexpr uintptr_t RGB_VRAM_BASE = 0x20000000u;
static constexpr uint16_t LCD_W = 480;
static constexpr uint16_t LCD_H = 480;

// A frame-buffer panel whose lines are rows of QEMU's VRAM window.
class Panel_QemuRGB : public lgfx::Panel_FrameBufferBase
{
  public:
    Panel_QemuRGB(void)
    {
        // Native little-endian RGB565, which is what the virtual panel reads at 16 bpp.
        _write_depth = lgfx::color_depth_t::rgb565_nonswapped;
        _read_depth = lgfx::color_depth_t::rgb565_nonswapped;
    }

    bool init(bool use_reset) override
    {
        if (!wg1200QemuDetected()) {
            // 0x20000000 / 0x21000000 do not exist on silicon: never touch them there.
            return false;
        }
        if (!lgfx::Panel_FrameBufferBase::init(use_reset)) {
            return false;
        }
        static uint8_t *lines[LCD_H];
        uint8_t *fb = reinterpret_cast<uint8_t *>(RGB_VRAM_BASE);
        memset(fb, 0, static_cast<size_t>(LCD_W) * LCD_H * 2);
        for (int y = 0; y < LCD_H; ++y) {
            lines[y] = fb + static_cast<size_t>(y) * LCD_W * 2;
        }
        _lines_buffer = lines;
        regs()->win_size = (static_cast<uint32_t>(LCD_W) << 16) | LCD_H;
        regs()->bpp = 16;
        // Announce the frame at the end of every write (see display()).
        _auto_display = true;
        present();
        return true;
    }

    // The base class writes the PSRAM data cache back here; the VRAM window has no cache. Announce
    // the whole frame instead: QEMU copies it out of guest memory on its next console refresh or
    // screendump and clears ENA, so a dump taken at any moment is one complete frame.
    void display(uint_fast16_t, uint_fast16_t, uint_fast16_t, uint_fast16_t) override { present(); }

    lgfx::color_depth_t setColorDepth(lgfx::color_depth_t) override { return _write_depth; }

    uint32_t frames(void) const { return _frames; }

  private:
    static RgbRegs *regs(void) { return reinterpret_cast<RgbRegs *>(RGB_REG_BASE); }

    void present(void)
    {
        regs()->update_from = 0;
        regs()->update_to = (static_cast<uint32_t>(LCD_W) << 16) | LCD_H;
        regs()->update_content = RGB_VRAM_BASE;
        regs()->update_status = 1;
        _frames++;
    }

    uint32_t _frames = 0;
};

// The backlight level is recorded, not emulated.
class Light_Qemu : public lgfx::ILight
{
  public:
    bool init(uint8_t brightness) override
    {
        _level = brightness;
        return true;
    }
    void setBrightness(uint8_t brightness) override { _level = brightness; }

  private:
    uint8_t _level = 0;
};

} // namespace wg1200qemu

// Same surface as LGFX_WG1200 (CUSTOM_TOUCH_DRIVER flavour), as device-ui's LGFXDriver<> uses it.
class LGFX_WG1200_QEMU : public lgfx::LGFX_Device
{
    wg1200qemu::Panel_QemuRGB _panel_instance;
    wg1200qemu::Light_Qemu _light_instance;

  public:
    const uint16_t screenWidth = wg1200qemu::LCD_W;
    const uint16_t screenHeight = wg1200qemu::LCD_H;

    bool hasButton(void) { return true; }

    LGFX_WG1200_QEMU(void)
    {
        auto cfg = _panel_instance.config();
        cfg.memory_width = wg1200qemu::LCD_W;
        cfg.memory_height = wg1200qemu::LCD_H;
        cfg.panel_width = wg1200qemu::LCD_W;
        cfg.panel_height = wg1200qemu::LCD_H;
        cfg.offset_x = 0;
        cfg.offset_y = 0;
        cfg.offset_rotation = 0;
        cfg.pin_cs = -1;
        cfg.pin_rst = -1;
        cfg.pin_busy = -1;
        _panel_instance.config(cfg);
        _panel_instance.light(&_light_instance);
        setPanel(&_panel_instance);
    }

    // CUSTOM_TOUCH_DRIVER interface: the virtual touch panel is driven by the QEMU scene director.
    LGFX_WG1200_QEMU *touch(void) { return this; }
    int8_t getTouchInt(void) { return -1; }
    bool getTouchXY(uint16_t *touchX, uint16_t *touchY) { return wg1200QemuTouch(touchX, touchY); }
    void wakeup(void) {}
    void sleep(void) {}
};

#endif // __has_include(<LovyanGFX.hpp>)
#endif // __cplusplus
