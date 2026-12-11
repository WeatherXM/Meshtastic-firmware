#include "configuration.h"

#if defined(WG1200) && defined(WG1200_QEMU)

/*
 * WeatherXM WG1200 under Espressif's ESP32-S3 QEMU (QEMU-ONLY).
 *
 * Compiled only into the `weatherxm-wg1200-tft-qemu` PlatformIO env. It supplies the three things
 * the emulated machine cannot: a mesh to listen to, somebody to operate the touch screen, and a
 * way to tell the host when a frame is worth saving.
 *
 *   1. Simulated mesh. Three WeatherXM stations "transmit" NodeInfo, Position, environment
 *      Telemetry and a text message. The packets enter through Router::enqueueReceivedMessage(),
 *      exactly where the SX1262 driver hands over a received frame, so NodeDB, the Meshtastic UI
 *      and WeatherXMModule see them through their normal code paths.
 *   2. Scene director. An LVGL timer walks the real UI: it sends LV_EVENT_CLICKED to the real
 *      navigation buttons and opens WeatherXMTFTView.
 *   3. Capture handshake. Once a scene is drawn it prints `WG1200_QEMU: SHOT <name>` on UART0 and
 *      holds the scene; variants/esp32s3/weatherxm-wg1200/wg1200_qemu.py pauses the VM on that
 *      line and saves the panel.
 *
 * Nothing here is drawn by this file: every pixel comes from device-ui and WeatherXMTFTView.
 */

#include "wg1200_qemu.h"

#include "NodeDB.h"
#include "RTC.h"
#include "RadioInterface.h"
#include "Router.h"
#include "concurrency/OSThread.h"
#include "main.h"
#include "mesh-pb-constants.h"
#include "mesh/generated/meshtastic/telemetry.pb.h"
#include "modules/WeatherXM/WeatherXMModule.h"

#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

// hw/xtensa/esp32s3.c stores "QEMU" at APB_CTRL (SYSCON) + 0x3F8. On silicon this word is not that
// value, so it tells the emulator and a real chip apart.
#define WG1200_QEMU_SIGNATURE_REG (*(volatile uint32_t *)(0x60026000u + 0x3F8u))
#define WG1200_QEMU_SIGNATURE 0x51454d55u

bool wg1200QemuDetected(void)
{
    return WG1200_QEMU_SIGNATURE_REG == WG1200_QEMU_SIGNATURE;
}

void wg1200QemuRequireEmulator(void)
{
    if (wg1200QemuDetected()) {
        // The boot check reads the slot from this line (the bootloader's own log is off).
        const esp_partition_t *running = esp_ota_get_running_partition();
        esp_rom_printf("\nWG1200_QEMU: emulator detected (qemu-system-xtensa -M esp32s3), running from %s @ 0x%x\n",
                       running ? running->label : "?", running ? (unsigned)running->address : 0u);
        return;
    }
    // A QEMU image has no LCD_CAM, expander, radio or touch driver in it: refuse to run a WG1200.
    for (;;) {
        esp_rom_printf("WG1200_QEMU: this image only runs under qemu-system-xtensa -M esp32s3. Halting.\n");
        vTaskDelay(pdMS_TO_TICKS(5000));
    }
}

// ---- virtual touch panel -------------------------------------------------------------------
static volatile bool s_touchPressed = false;
static volatile uint16_t s_touchX = 0;
static volatile uint16_t s_touchY = 0;

bool wg1200QemuTouch(uint16_t *x, uint16_t *y)
{
    if (!s_touchPressed) {
        return false;
    }
    *x = s_touchX;
    *y = s_touchY;
    return true;
}

// ---- radio ---------------------------------------------------------------------------------
namespace
{

// Stands in for the SX1262. What the firmware transmits (rebroadcasts of the simulated stations,
// its own NodeInfo, ...) goes on an air nobody listens to; what it "receives" is put into the
// router by the simulated mesh below.
class QemuRadio : public RadioInterface
{
  public:
    ErrorCode send(meshtastic_MeshPacket *p) override
    {
        txCount++;
        packetPool.release(p);
        return ERRNO_OK;
    }

    // LongFast is about 1 kbit/s on the air; close enough for the airtime bookkeeping.
    uint32_t getPacketTime(uint32_t totalPacketLen, bool) override { return (totalPacketLen + 20) * 8; }

    uint32_t txCount = 0;
};

} // namespace

std::unique_ptr<RadioInterface> wg1200QemuCreateRadio()
{
    std::unique_ptr<RadioInterface> radio(new QemuRadio());
    if (!radio->init()) {
        return nullptr;
    }
    LOG_INFO("WG1200_QEMU: simulated radio in place of the SX1262");
    return radio;
}

// ---- simulated mesh ------------------------------------------------------------------------
namespace
{

struct MockStation {
    uint32_t nodeNum;
    const char *longName;
    const char *shortName;
    int32_t latitudeI;
    int32_t longitudeI;
    int32_t altitude;
    float temperature;
    float humidity;
    float pressure;
    float lux;
    float uvIndex;
    float windSpeed;
    float windGust;
    uint16_t windDirection;
    float rain1h;
    float rain24h;
    int16_t rssi;
    float snr;
    uint8_t hopsAway;
};

// Fictional stations around Athens. Node numbers and names are made up for the emulator.
const MockStation kStations[] = {
    {0x01628cfa, "WeatherXM WS1300 8CFA", "8CFA", 379838000, 237275000, 152, 22.4f, 54.0f, 1007.5f, 71300.0f, 6.0f, 3.1f, 5.4f,
     42, 0.0f, 2.54f, -71, 9.5f, 0},
    {0x0a7741b7, "WeatherXM WS2000 41B7", "41B7", 380419000, 238056000, 236, 19.8f, 63.0f, 1009.1f, 52400.0f, 4.0f, 5.6f, 8.9f,
     276, 0.6f, 4.80f, -88, 4.25f, 1},
    {0x3c9e603c, "WeatherXM WG1200 603C", "603C", 379402000, 236469000, 18, 24.1f, 48.0f, 1006.2f, 86900.0f, 7.0f, 1.8f, 2.5f,
     181, 0.0f, 0.00f, -64, 11.0f, 0},
};
const size_t kStationCount = sizeof(kStations) / sizeof(kStations[0]);

volatile uint32_t s_meshRounds = 0;

meshtastic_MeshPacket *allocMock(const MockStation &s, meshtastic_PortNum port)
{
    meshtastic_MeshPacket *p = packetPool.allocZeroed();
    if (!p) {
        return nullptr;
    }
    p->from = s.nodeNum;
    p->to = NODENUM_BROADCAST;
    p->id = generatePacketId();
    p->channel = 0;
    p->hop_start = 3;
    p->hop_limit = 3 - s.hopsAway;
    p->rx_rssi = s.rssi;
    p->rx_snr = s.snr;
    p->which_payload_variant = meshtastic_MeshPacket_decoded_tag;
    p->decoded.portnum = port;
    return p;
}

void sendMock(meshtastic_MeshPacket *p)
{
    if (p && router) {
        router->enqueueReceivedMessage(p);
    } else if (p) {
        packetPool.release(p);
    }
}

void sendNodeInfo(const MockStation &s)
{
    meshtastic_MeshPacket *p = allocMock(s, meshtastic_PortNum_NODEINFO_APP);
    if (!p) {
        return;
    }
    meshtastic_User user = meshtastic_User_init_zero;
    snprintf(user.id, sizeof(user.id), "!%08x", (unsigned int)s.nodeNum);
    snprintf(user.long_name, sizeof(user.long_name), "%s", s.longName);
    snprintf(user.short_name, sizeof(user.short_name), "%s", s.shortName);
    user.hw_model = meshtastic_HardwareModel_PRIVATE_HW;
    user.role = meshtastic_Config_DeviceConfig_Role_SENSOR;
    p->decoded.payload.size =
        pb_encode_to_bytes(p->decoded.payload.bytes, sizeof(p->decoded.payload.bytes), &meshtastic_User_msg, &user);
    sendMock(p);
}

void sendPosition(const MockStation &s)
{
    meshtastic_MeshPacket *p = allocMock(s, meshtastic_PortNum_POSITION_APP);
    if (!p) {
        return;
    }
    meshtastic_Position pos = meshtastic_Position_init_zero;
    pos.has_latitude_i = true;
    pos.latitude_i = s.latitudeI;
    pos.has_longitude_i = true;
    pos.longitude_i = s.longitudeI;
    pos.has_altitude = true;
    pos.altitude = s.altitude;
    pos.location_source = meshtastic_Position_LocSource_LOC_MANUAL;
    p->decoded.payload.size =
        pb_encode_to_bytes(p->decoded.payload.bytes, sizeof(p->decoded.payload.bytes), &meshtastic_Position_msg, &pos);
    sendMock(p);
}

// `round` moves the readings a little, so the min / max lines of the cards have something to show.
void sendEnvironment(const MockStation &s, uint32_t round)
{
    meshtastic_MeshPacket *p = allocMock(s, meshtastic_PortNum_TELEMETRY_APP);
    if (!p) {
        return;
    }
    static const float kDrift[] = {0.0f, 0.4f, -0.3f, 0.7f, -0.6f, 0.2f};
    const float d = kDrift[round % (sizeof(kDrift) / sizeof(kDrift[0]))];

    meshtastic_Telemetry t = meshtastic_Telemetry_init_zero;
    t.which_variant = meshtastic_Telemetry_environment_metrics_tag;
    meshtastic_EnvironmentMetrics &env = t.variant.environment_metrics;
    env.has_temperature = true;
    env.temperature = s.temperature + d;
    env.has_relative_humidity = true;
    env.relative_humidity = s.humidity - 2.0f * d;
    env.has_barometric_pressure = true;
    env.barometric_pressure = s.pressure + 0.5f * d;
    env.has_lux = true;
    env.lux = s.lux + 900.0f * d;
    env.has_uv_lux = true;
    env.uv_lux = s.uvIndex;
    env.has_wind_speed = true;
    env.wind_speed = s.windSpeed + 0.5f * d;
    env.has_wind_gust = true;
    env.wind_gust = s.windGust + 0.8f * d;
    env.has_wind_direction = true;
    env.wind_direction = s.windDirection;
    env.has_rainfall_1h = true;
    env.rainfall_1h = s.rain1h;
    env.has_rainfall_24h = true;
    env.rainfall_24h = s.rain24h;
    p->decoded.payload.size =
        pb_encode_to_bytes(p->decoded.payload.bytes, sizeof(p->decoded.payload.bytes), &meshtastic_Telemetry_msg, &t);
    sendMock(p);
}

void sendText(const MockStation &s, const char *text)
{
    meshtastic_MeshPacket *p = allocMock(s, meshtastic_PortNum_TEXT_MESSAGE_APP);
    if (!p) {
        return;
    }
    const size_t len = strnlen(text, sizeof(p->decoded.payload.bytes));
    memcpy(p->decoded.payload.bytes, text, len);
    p->decoded.payload.size = len;
    sendMock(p);
}

// One station per run, so the router's receive queue never backs up.
class MockMeshThread : public concurrency::OSThread
{
  public:
    MockMeshThread() : concurrency::OSThread("Wg1200QemuMesh") { setIntervalFromNow(4000); }

  protected:
    int32_t runOnce() override
    {
        if (!router || !nodeDB) {
            return 1000;
        }
        const MockStation &s = kStations[step % kStationCount];
        const uint32_t round = step / kStationCount;
        if (round == 0) {
            sendNodeInfo(s);
            sendPosition(s);
        }
        sendEnvironment(s, round);
        if (round == 1 && step % kStationCount == 0) {
            sendText(kStations[0], "WS1300 8CFA online: 22.4 C, wind 3.1 m/s NE");
        }
        if (round == 1 && step % kStationCount == 1) {
            sendText(kStations[1], "WS2000 41B7: light rain, 0.6 mm in the last hour");
        }
        step++;
        if (step % kStationCount == 0) {
            s_meshRounds = step / kStationCount;
            LOG_INFO("WG1200_QEMU: simulated mesh round %u (%u stations)", (unsigned)s_meshRounds, (unsigned)kStationCount);
        }
        // Three quick rounds to fill the UI, then a slow trickle.
        return (step < 3 * kStationCount) ? 700 : 5000;
    }

  private:
    uint32_t step = 0;
};

MockMeshThread *s_meshThread = nullptr;

} // namespace

// main.cpp calls this (weak hook) once the router and the modules exist.
void lateInitVariant()
{
    if (!wg1200QemuDetected()) {
        return;
    }
    if (!s_meshThread) {
#ifdef BUILD_EPOCH
        // No RTC, GPS or network here: give the clock a time (noon of the build day), so the UI can
        // tell how long ago a station was heard.
        struct timeval tv = {static_cast<time_t>(BUILD_EPOCH) + 12 * 3600, 0};
        perhapsSetRTC(RTCQualityNTP, &tv);
#endif
        s_meshThread = new MockMeshThread();
        LOG_INFO("WG1200_QEMU: simulated mesh started (%u WeatherXM stations)", (unsigned)kStationCount);
    }
}

// ---- scene director ------------------------------------------------------------------------
#if HAS_TFT

#include "lvgl.h"
#include "modules/WeatherXM/WeatherXMTFTView.h"
#include "screens.h"

namespace
{

void click(lv_obj_t *obj)
{
    if (obj) {
        lv_obj_send_event(obj, LV_EVENT_CLICKED, nullptr);
    }
}

void sceneHome()
{
    click(objects.home_button);
}
// Stepping forth and back restarts the module's 10 s station rotation, so the weather scenes
// that follow each other show one station.
void holdStation()
{
    if (weatherXMModule && weatherXMModule->getActiveStationCount() > 1) {
        weatherXMModule->nextStation();
        weatherXMModule->prevStation();
    }
}
void sceneWeather()
{
    holdStation();
    WeatherXMTFTView::show();
    WeatherXMTFTView::qemuScrollTo(0);
}
void sceneWeatherMid()
{
    holdStation();
    WeatherXMTFTView::update();
    WeatherXMTFTView::qemuScrollTo(330);
}
void sceneWeatherEnd()
{
    holdStation();
    WeatherXMTFTView::update();
    WeatherXMTFTView::qemuScrollTo(100000);
}
void sceneWeatherImperial()
{
    holdStation();
    if (weatherXMModule && !weatherXMModule->isImperial()) {
        weatherXMModule->toggleUnits();
    }
    WeatherXMTFTView::update();
    WeatherXMTFTView::qemuScrollTo(0);
}
void sceneNodes()
{
    if (weatherXMModule && weatherXMModule->isImperial()) {
        weatherXMModule->toggleUnits();
        WeatherXMTFTView::update();
    }
    click(objects.nodes_button);
}
void sceneGroups()
{
    click(objects.groups_button);
}
void sceneMessages()
{
    click(objects.messages_button);
}
// The first entry of the chat list: the primary channel, where the simulated stations wrote.
void sceneChat()
{
    if (objects.chats_panel && lv_obj_get_child_count(objects.chats_panel) > 0) {
        click(lv_obj_get_child(objects.chats_panel, 0));
    }
}
void sceneSettings()
{
    click(objects.settings_button);
}

struct Scene {
    const char *name;
    void (*enter)();
};

const Scene kScenes[] = {
    {"home", sceneHome},
    {"weather", sceneWeather},
    {"weather-2", sceneWeatherMid},
    {"weather-3", sceneWeatherEnd},
    {"weather-imperial", sceneWeatherImperial},
    {"nodes", sceneNodes},
    {"channels", sceneGroups},
    {"messages", sceneMessages},
    {"chat", sceneChat},
    {"settings", sceneSettings},
};
const size_t kSceneCount = sizeof(kScenes) / sizeof(kScenes[0]);

constexpr uint32_t kTickMs = 100;
constexpr uint32_t kSettleMs = 900;        // after a scene change, before it may be captured
constexpr uint32_t kSettleMaxMs = 2500;    // ... at the latest (a text cursor blinks forever)
constexpr uint32_t kHoldMs = 1500;         // a captured scene stays this long
constexpr uint32_t kBootShotAfterMs = 600; // the boot logo is on screen this long first
constexpr uint32_t kMeshRoundsWanted = 3;

enum class Phase { Boot, WaitMain, Enter, Settle, Hold, Idle };

Phase s_phase = Phase::Boot;
size_t s_scene = 0;
uint32_t s_since = 0; // ticks in the current phase
uint32_t s_shots = 0;
bool s_announcedDone = false;

void go(Phase phase)
{
    s_phase = phase;
    s_since = 0;
}

// The frame is complete in the panel's buffer when this returns; the line reaches the host after.
void shot(const char *name)
{
    lv_refr_now(nullptr);
    s_shots++;
    LOG_INFO("WG1200_QEMU: SHOT %s", name);
}

bool mainUiUp()
{
    return objects.main_screen && lv_screen_active() == objects.main_screen && objects.home_panel && objects.home_button;
}

void directorTick(lv_timer_t *)
{
    // The UI is being watched: keep the screen saver away.
    lv_display_trigger_activity(nullptr);
    s_since++;
    const uint32_t elapsed = s_since * kTickMs;

    switch (s_phase) {
    case Phase::Boot:
        if (mainUiUp()) {
            go(Phase::WaitMain);
        } else if (objects.boot_screen && lv_screen_active() == objects.boot_screen && lv_anim_count_running() == 0 &&
                   elapsed >= kBootShotAfterMs) {
            shot("boot");
            go(Phase::WaitMain);
        }
        break;

    case Phase::WaitMain:
        // The Meshtastic UI is through its own start-up and the simulated stations were heard.
        if (mainUiUp() && s_meshRounds >= kMeshRoundsWanted && lv_anim_count_running() == 0) {
            LOG_INFO("WG1200_QEMU: UI ready, %u simulated mesh rounds", (unsigned)s_meshRounds);
            s_scene = 0;
            go(Phase::Enter);
        }
        break;

    case Phase::Enter:
        kScenes[s_scene].enter();
        go(Phase::Settle);
        break;

    case Phase::Settle:
        if (elapsed >= kSettleMs && (lv_anim_count_running() == 0 || elapsed >= kSettleMaxMs)) {
            if (!s_announcedDone) {
                shot(kScenes[s_scene].name);
            }
            go(Phase::Hold);
        }
        break;

    case Phase::Hold:
        if (elapsed >= kHoldMs) {
            s_scene++;
            if (s_scene >= kSceneCount) {
                if (!s_announcedDone) {
                    s_announcedDone = true;
                    LOG_INFO("WG1200_QEMU: DONE shots=%u", (unsigned)s_shots);
                }
                // Keep walking the scenes, for a live window.
                s_scene = 0;
            }
            go(Phase::Enter);
        }
        break;

    case Phase::Idle:
        break;
    }
}

} // namespace

void wg1200QemuUiInit(void)
{
    if (!wg1200QemuDetected()) {
        return;
    }
    lv_timer_create(directorTick, kTickMs, nullptr);
    LOG_INFO("WG1200_QEMU: scene director started (%u scenes)", (unsigned)kSceneCount);
}

#else

void wg1200QemuUiInit(void) {}

#endif // HAS_TFT

#endif // WG1200 && WG1200_QEMU
