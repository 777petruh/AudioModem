package com.audiomodem.spp;

import android.Manifest;
import android.annotation.SuppressLint;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.ServiceConnection;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.os.IBinder;
import android.text.Editable;
import android.text.InputFilter;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.EditText;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.SeekBar;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;

import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.NonNull;
import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.content.ContextCompat;
import androidx.recyclerview.widget.LinearLayoutManager;
import androidx.recyclerview.widget.RecyclerView;

import com.google.android.material.materialswitch.MaterialSwitch;
import com.google.android.material.tabs.TabLayout;

import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;

public class MainActivity extends AppCompatActivity implements ModemService.Listener {

    private static final String TAG = "AudioModem";

    private ModemService service;
    private boolean bound;
    private boolean suppressUiCallbacks;
    private int inputMinHeight;
    private int inputMaxHeight;

    // Views
    private View statusDot;
    private TextView textStatus, textTxState;
    private TabLayout tabLayout;
    private View pageTerminal, pageSettings, pageDebug;

    private RecyclerView logRecycler, rawRecycler;
    private LogAdapter logAdapter, rawAdapter;
    private EditText editMessage;
    private TextView textByteCount;
    private MaterialSwitch switchDebug, switchTone, switchSetup, switchDebugTab, switchDataPrefix;
    private Spinner spinnerDevices;
    private TextView textDeviceStatus;
    private RadioGroup radioBaud;
    private RadioButton radioBaud300, radioBaud600;
    private SeekBar seekVolume;
    private TextView textVolume;

    private final List<BluetoothDevice> pairedDevices = new ArrayList<>();
    private final List<String> pairedAddresses = new ArrayList<>();
    private final List<String> deviceLabels = new ArrayList<>();
    private ArrayAdapter<String> spinnerAdapter;
    private String selectedAddress = "";

    private final SimpleDateFormat timeFmt = new SimpleDateFormat("HH:mm:ss", Locale.getDefault());

    private final ActivityResultLauncher<String[]> permissionLauncher =
            registerForActivityResult(new ActivityResultContracts.RequestMultiplePermissions(),
                    granted -> refreshDevices());

    private final ServiceConnection connection = new ServiceConnection() {
        @Override
        public void onServiceConnected(ComponentName name, IBinder binder) {
            service = ((ModemService.LocalBinder) binder).getService();
            bound = true;
            service.addListener(MainActivity.this);
            LogStore.get().addListener(logStoreListener);
            syncAll();
        }

        @Override
        public void onServiceDisconnected(ComponentName name) {
            bound = false;
            service = null;
        }
    };

    private final LogStore.Listener logStoreListener = new LogStore.Listener() {
        @Override
        public void onEntryAdded(LogEntry entry) {
            runOnUiThread(() -> appendEntry(entry));
        }

        @Override
        public void onCleared() {
            runOnUiThread(() -> {
                logAdapter.clear();
                rawAdapter.clear();
            });
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        bindViews();
        setupTabs();
        setupLists();
        setupInputs();
        setupSettings();

        // Восстановить журнал, накопленный до пересоздания Activity.
        for (LogEntry e : LogStore.get().snapshot()) appendEntry(e);

        requestNeededPermissions();
        handleSharedText(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleSharedText(intent);
    }

    /** Текст, отправленный в приложение через «Поделиться» (ACTION_SEND, text/plain). */
    private void handleSharedText(Intent intent) {
        if (intent == null || !Intent.ACTION_SEND.equals(intent.getAction())) return;
        CharSequence shared = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
        if (shared == null) return;
        String original = shared.toString();
        if (original.isEmpty()) return;
        // Ссылки убираем: нужен только текст. Если после чистки ничего не осталось,
        // пробуем заголовок из EXTRA_SUBJECT.
        String text = SharedTextUtil.stripLinks(original);
        if (text.isEmpty()) {
            CharSequence subject = intent.getCharSequenceExtra(Intent.EXTRA_SUBJECT);
            if (subject != null) text = SharedTextUtil.stripLinks(subject.toString());
        }
        if (text.isEmpty()) {
            toast(getString(R.string.share_link_only));
            return;
        }
        editMessage.setText(text);
        editMessage.setSelection(editMessage.getText().length());
        if (tabLayout != null && tabLayout.getTabAt(0) != null) {
            tabLayout.selectTab(tabLayout.getTabAt(0));
        }
        toast(getString(R.string.shared_inserted));
    }

    @Override
    protected void onStart() {
        super.onStart();
        Intent intent = new Intent(this, ModemService.class);
        bindService(intent, connection, Context.BIND_AUTO_CREATE);
    }

    @Override
    protected void onStop() {
        super.onStop();
        LogStore.get().removeListener(logStoreListener);
        if (bound) {
            if (service != null) service.removeListener(this);
            unbindService(connection);
            bound = false;
            service = null;
        }
    }

    // ================== ИНИЦИАЛИЗАЦИЯ UI ==================

    private void bindViews() {
        statusDot = findViewById(R.id.statusDot);
        textStatus = findViewById(R.id.textStatus);
        textTxState = findViewById(R.id.textTxState);
        tabLayout = findViewById(R.id.tabLayout);
        pageTerminal = findViewById(R.id.pageTerminal);
        pageSettings = findViewById(R.id.pageSettings);
        pageDebug = findViewById(R.id.pageDebug);

        logRecycler = findViewById(R.id.logRecycler);
        rawRecycler = findViewById(R.id.rawRecycler);
        editMessage = findViewById(R.id.editMessage);
        textByteCount = findViewById(R.id.textByteCount);

        switchDebug = findViewById(R.id.switchDebug);
        switchTone = findViewById(R.id.switchTone);
        switchSetup = findViewById(R.id.switchSetup);
        switchDebugTab = findViewById(R.id.switchDebugTab);
        switchDataPrefix = findViewById(R.id.switchDataPrefix);

        spinnerDevices = findViewById(R.id.spinnerDevices);
        textDeviceStatus = findViewById(R.id.textDeviceStatus);
        radioBaud = findViewById(R.id.radioBaud);
        radioBaud300 = findViewById(R.id.radioBaud300);
        radioBaud600 = findViewById(R.id.radioBaud600);
        seekVolume = findViewById(R.id.seekVolume);
        textVolume = findViewById(R.id.textVolume);

        findViewById(R.id.buttonConnect).setOnClickListener(v -> onConnectClicked());
        findViewById(R.id.buttonRefresh).setOnClickListener(v -> refreshDevices());
        findViewById(R.id.buttonPingSetup).setOnClickListener(v -> onPingClicked());
        findViewById(R.id.buttonOverflow).setOnClickListener(this::showOverflowMenu);
        findViewById(R.id.buttonSend).setOnClickListener(v -> onSendClicked());
        findViewById(R.id.buttonApplyBaud).setOnClickListener(v -> onApplyBaud());
        findViewById(R.id.buttonApplyVol).setOnClickListener(v -> onApplyVolume());
        findViewById(R.id.buttonQuery).setOnClickListener(v -> onQueryState());
        findViewById(R.id.buttonDebugClear).setOnClickListener(v -> {
            LogStore.get().clear();
            toast("Журнал очищен");
        });
    }

    private void setupTabs() {
        tabLayout.addTab(tabLayout.newTab().setText(R.string.tab_terminal));
        tabLayout.addTab(tabLayout.newTab().setText(R.string.tab_settings));
        tabLayout.addTab(tabLayout.newTab().setText(R.string.tab_debug));
        tabLayout.addOnTabSelectedListener(new TabLayout.OnTabSelectedListener() {
            @Override
            public void onTabSelected(TabLayout.Tab tab) {
                pageTerminal.setVisibility(tab.getPosition() == 0 ? View.VISIBLE : View.GONE);
                pageSettings.setVisibility(tab.getPosition() == 1 ? View.VISIBLE : View.GONE);
                pageDebug.setVisibility(tab.getPosition() == 2 ? View.VISIBLE : View.GONE);
            }

            @Override
            public void onTabUnselected(TabLayout.Tab tab) {}

            @Override
            public void onTabReselected(TabLayout.Tab tab) {}
        });
    }

    private void setupLists() {
        logAdapter = new LogAdapter(false);
        rawAdapter = new LogAdapter(true);
        logRecycler.setLayoutManager(new LinearLayoutManager(this));
        logRecycler.setAdapter(logAdapter);
        rawRecycler.setLayoutManager(new LinearLayoutManager(this));
        rawRecycler.setAdapter(rawAdapter);
    }

    private void setupInputs() {
        editMessage.setFilters(new InputFilter[]{new InputFilter.LengthFilter(8192)});
        // Поле растёт по мере набора (как в Telegram): 1..8 строк, дальше прокрутка.
        inputMinHeight = editMessage.getPaddingTop() + editMessage.getPaddingBottom()
                + editMessage.getLineHeight();
        inputMaxHeight = inputMinHeight + editMessage.getLineHeight() * 7;
        editMessage.addTextChangedListener(new TextWatcher() {
            @Override
            public void beforeTextChanged(CharSequence s, int start, int count, int after) {}

            @Override
            public void onTextChanged(CharSequence s, int start, int before, int count) {}

            @Override
            public void afterTextChanged(Editable s) {
                String text = s.toString();
                // Для отправки переводы строк заменяются пробелом (протокол строковый),
                // поэтому и размер считаем по нормализованному тексту.
                String wireText = ModemService.normalizeForWire(text);
                int bytes = wireText.getBytes(StandardCharsets.UTF_8).length;
                String compressed = TextCompression.compress(wireText);
                int wireBytes = compressed.getBytes(StandardCharsets.UTF_8).length;
                boolean compressedOn = !compressed.equals(wireText);
                String label = bytes + " / " + ModemProtocol.MAX_MESSAGE_BYTES + " байт UTF-8";
                if (compressedOn) label += " → сжато " + wireBytes + " байт";
                textByteCount.setText(label);
                textByteCount.setTextColor(wireBytes > ModemProtocol.MAX_MESSAGE_BYTES
                        ? ContextCompat.getColor(MainActivity.this, R.color.log_error)
                        : ContextCompat.getColor(MainActivity.this, R.color.log_system));
                // getLineCount() обновляется только после переразметки текста,
                // поэтому пересчитываем высоту в следующем кадре (иначе при вставке
                // сразу большого текста поле оставалось высотой в одну строку).
                editMessage.post(() -> resizeInput(inputMinHeight, inputMaxHeight));
            }
        });
        textByteCount.setText("0 / " + ModemProtocol.MAX_MESSAGE_BYTES + " байт UTF-8");
    }

    /** Высота поля ввода по числу строк текста в пределах [minHeight, maxHeight]. */
    private void resizeInput(int minHeight, int maxHeight) {
        int lines = Math.max(1, editMessage.getLineCount());
        int h = Math.min(maxHeight, Math.max(minHeight, editMessage.getLineHeight() * lines
                + editMessage.getPaddingTop() + editMessage.getPaddingBottom()));
        ViewGroup.LayoutParams lp = editMessage.getLayoutParams();
        if (lp.height != h) {
            lp.height = h;
            editMessage.setLayoutParams(lp);
        }
    }

    private void setupSettings() {
        spinnerAdapter = new ArrayAdapter<>(this, android.R.layout.simple_spinner_item, deviceLabels);
        spinnerAdapter.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        spinnerDevices.setAdapter(spinnerAdapter);
        spinnerDevices.setOnItemSelectedListener(new AdapterView.OnItemSelectedListener() {
            @Override
            public void onItemSelected(AdapterView<?> parent, View view, int position, long id) {
                if (position >= 0 && position < pairedAddresses.size()) {
                    selectedAddress = pairedAddresses.get(position);
                    getSharedPreferences("modem", MODE_PRIVATE)
                            .edit().putString("last_device", selectedAddress).apply();
                }
            }

            @Override
            public void onNothingSelected(AdapterView<?> parent) {}
        });

        switchDebug.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (suppressUiCallbacks) return;
            if (service == null) return;
            service.requestDebug(isChecked);
            if (isChecked && !service.isConnected()) {
                toast(getString(R.string.toast_not_connected));
            }
        });
        switchDebugTab.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (suppressUiCallbacks) return;
            if (service != null) service.requestDebug(isChecked);
        });
        switchTone.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (suppressUiCallbacks) return;
            if (service == null || !service.isConnected()) {
                if (!suppressUiCallbacks) {
                    suppressUiCallbacks = true;
                    buttonView.setChecked(!isChecked);
                    suppressUiCallbacks = false;
                }
                toast(getString(R.string.toast_not_connected));
                return;
            }
            boolean ok = service.sendCommand(isChecked ? "CMD:TONE=1" : "CMD:TONE=0");
            if (!ok) toast(getString(R.string.toast_not_connected));
        });
        switchSetup.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (suppressUiCallbacks) return;
            if (service == null || !service.isConnected()) {
                suppressUiCallbacks = true;
                buttonView.setChecked(!isChecked);
                suppressUiCallbacks = false;
                toast(getString(R.string.toast_not_connected));
                return;
            }
            boolean ok = service.sendCommand(isChecked ? "CMD:MODE=SETUP" : "CMD:MODE=WORK");
            if (!ok) toast(getString(R.string.toast_not_connected));
        });
        switchDataPrefix.setOnCheckedChangeListener((buttonView, isChecked) -> {
            if (suppressUiCallbacks) return;
            if (service != null) service.setDataPrefixEnabled(isChecked);
        });

        seekVolume.setMax(ModemProtocol.MAX_VOL - ModemProtocol.MIN_VOL);
        seekVolume.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override
            public void onProgressChanged(SeekBar seekBar, int progress, boolean fromUser) {
                textVolume.setText(String.valueOf(ModemProtocol.MIN_VOL + progress));
            }

            @Override
            public void onStartTrackingTouch(SeekBar seekBar) {}

            @Override
            public void onStopTrackingTouch(SeekBar seekBar) {}
        });
        seekVolume.setProgress(45 - ModemProtocol.MIN_VOL);
        textVolume.setText("45");
    }

    // ================== РАЗРЕШЕНИЯ ==================

    private void requestNeededPermissions() {
        List<String> needed = new ArrayList<>();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT)
                    != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_CONNECT);
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.POST_NOTIFICATIONS);
            }
        }
        if (!needed.isEmpty()) {
            permissionLauncher.launch(needed.toArray(new String[0]));
        } else {
            refreshDevices();
        }
    }

    private boolean hasBluetoothConnectPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT)
                    == PackageManager.PERMISSION_GRANTED;
        }
        return true;
    }

    // ================== УСТРОЙСТВА ==================

    @SuppressLint("MissingPermission")
    private void refreshDevices() {
        if (!hasBluetoothConnectPermission()) {
            textDeviceStatus.setText("Нет разрешения на Bluetooth");
            return;
        }
        BluetoothAdapter adapter = BluetoothAdapter.getDefaultAdapter();
        if (adapter == null) {
            textDeviceStatus.setText("Bluetooth недоступен");
            return;
        }
        if (!adapter.isEnabled()) {
            textDeviceStatus.setText(getString(R.string.toast_bt_off));
        }
        pairedDevices.clear();
        pairedAddresses.clear();
        deviceLabels.clear();

        String last = getSharedPreferences("modem", MODE_PRIVATE).getString("last_device", "");
        List<DeviceStore.Entry> known = DeviceStore.load(this);

        // Сопряжённые устройства из системы
        try {
            for (BluetoothDevice d : adapter.getBondedDevices()) {
                pairedDevices.add(d);
                pairedAddresses.add(d.getAddress());
                String name = d.getName() != null ? d.getName() : "(без имени)";
                deviceLabels.add(name + "  [" + d.getAddress() + "]");
            }
        } catch (SecurityException ignored) {
        }

        // Сохранённые ранее (если система их не вернула — устройства со статусом «сопряжено иначе»)
        for (DeviceStore.Entry e : known) {
            if (!pairedAddresses.contains(e.address)) {
                pairedDevices.add(null);
                pairedAddresses.add(e.address);
                deviceLabels.add(e.name + "  [" + e.address + "]");
            }
        }

        spinnerAdapter.notifyDataSetChanged();
        if (pairedDevices.isEmpty()) {
            deviceLabels.add("Нет сопряжённых устройств — сопрягите ESP32-AudioModem в настройках Bluetooth");
            spinnerAdapter.notifyDataSetChanged();
            textDeviceStatus.setText("Сопрягите ESP32-AudioModem в системных настройках Bluetooth, затем обновите список.");
            return;
        }

        int select = -1;
        String prefer = selectedAddress.isEmpty() ? last : selectedAddress;
        for (int i = 0; i < pairedAddresses.size(); i++) {
            if (pairedAddresses.get(i).equals(prefer)) {
                select = i;
                break;
            }
        }
        if (select < 0) {
            for (int i = 0; i < pairedDevices.size(); i++) {
                BluetoothDevice d = pairedDevices.get(i);
                if (d != null && d.getName() != null && d.getName().contains("AudioModem")) {
                    select = i;
                    break;
                }
            }
        }
        if (select >= 0) spinnerDevices.setSelection(select);
        textDeviceStatus.setText("Найдено устройств: " + pairedDevices.size());
    }

    @SuppressLint("MissingPermission")
    private void onConnectClicked() {
        if (service == null) return;
        if (service.isConnected()) {
            service.disconnect();
            return;
        }
        if (!hasBluetoothConnectPermission()) {
            toast(getString(R.string.toast_permission_bt));
            requestNeededPermissions();
            return;
        }
        if (pairedDevices.isEmpty()) {
            toast(getString(R.string.toast_no_device));
            return;
        }
        int pos = spinnerDevices.getSelectedItemPosition();
        if (pos < 0 || pos >= pairedDevices.size()) {
            toast(getString(R.string.toast_no_device));
            return;
        }
        BluetoothDevice device = pairedDevices.get(pos);
        if (device == null) {
            // Сохранённое устройство не отдано в списке сопряжённых — пробуем по MAC.
            try {
                BluetoothAdapter adapter = BluetoothAdapter.getDefaultAdapter();
                String addr = pairedAddresses.get(pos);
                if (addr.isEmpty()) {
                    toast("Устройство не сопряжено");
                    return;
                }
                device = adapter.getRemoteDevice(addr);
            } catch (Exception e) {
                toast("Устройство недоступно: " + e.getMessage());
                return;
            }
        }
        BluetoothAdapter adapter = BluetoothAdapter.getDefaultAdapter();
        if (adapter == null || !adapter.isEnabled()) {
            toast(getString(R.string.toast_bt_off));
            return;
        }
        String name = device.getName() != null ? device.getName() : device.getAddress();
        rememberDevice(name, device.getAddress());
        startModemService();
        service.connect(device);
        textDeviceStatus.setText("Подключение к " + name + "…");
    }

    private void rememberDevice(String name, String address) {
        List<DeviceStore.Entry> entries = DeviceStore.load(this);
        boolean found = false;
        for (DeviceStore.Entry e : entries) {
            if (e.address.equals(address)) {
                found = true;
                break;
            }
        }
        if (!found) {
            entries.add(new DeviceStore.Entry(name, address));
            DeviceStore.save(this, entries);
        }
    }

    private void startModemService() {
        Intent intent = new Intent(this, ModemService.class);
        ContextCompat.startForegroundService(this, intent);
    }

    // ================== ДЕЙСТВИЯ ==================

    private void onPingClicked() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        service.sendCommand("PING");
    }

    private void toggleTone() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        ModemService.State st = service.getStateCopy();
        service.sendCommand(st.toneActive ? "CMD:TONE=0" : "CMD:TONE=1");
    }

    /** Меню действий в правом верхнем углу: PING, тестовый тон, очистка диалога. */
    private void showOverflowMenu(View anchor) {
        android.widget.PopupMenu popup = new android.widget.PopupMenu(this, anchor);
        popup.getMenuInflater().inflate(R.menu.toolbar_menu, popup.getMenu());
        boolean toneOn = service != null && service.getStateCopy().toneActive;
        android.view.MenuItem toneItem = popup.getMenu().findItem(R.id.action_tone);
        if (toneItem != null && toneOn) {
            toneItem.setTitle(R.string.action_tone_off);
        }
        popup.setOnMenuItemClickListener(item -> {
            int id = item.getItemId();
            if (id == R.id.action_ping) {
                onPingClicked();
                return true;
            } else if (id == R.id.action_tone) {
                toggleTone();
                return true;
            } else if (id == R.id.action_clear) {
                LogStore.get().clear();
                toast("Журнал очищен");
                return true;
            }
            return false;
        });
        popup.show();
    }

    private void onSendClicked() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        String text = editMessage.getText().toString();
        int result = service.sendMessage(text);
        if (result == ModemService.SEND_NOT_CONNECTED) {
            toast(getString(R.string.toast_not_connected));
        } else if (result == ModemService.SEND_EMPTY) {
            toast(getString(R.string.toast_empty_msg));
        } else if (result == ModemService.SEND_TOO_LONG) {
            toast(getString(R.string.toast_too_long));
        } else {
            editMessage.setText("");
        }
    }

    private void onApplyBaud() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        String baud = radioBaud600.isChecked() ? "600" : "300";
        service.sendCommand("CMD:BAUD=" + baud);
    }

    private void onApplyVolume() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        int vol = ModemProtocol.MIN_VOL + seekVolume.getProgress();
        service.sendCommand("CMD:VOL=" + vol);
    }

    private void onQueryState() {
        if (service == null || !service.isConnected()) {
            toast(getString(R.string.toast_not_connected));
            return;
        }
        service.sendCommand("CMD:BAUD?");
    }

    // ================== ОБНОВЛЕНИЕ СОСТОЯНИЯ ==================

    @Override
    public void onStateChanged() {
        runOnUiThread(this::syncAll);
    }

    private void syncAll() {
        if (service == null) return;
        ModemService.State st = service.getStateCopy();
        suppressUiCallbacks = true;

        statusDot.setBackgroundResource(st.connected ? R.drawable.dot_on : R.drawable.dot_off);
        textStatus.setText(st.connected
                ? getString(R.string.status_bt, st.deviceName)
                : getString(R.string.status_bt, getString(R.string.status_none)));

        String txText;
        int txColor;
        switch (st.txState) {
            case ModemService.TX_SENDING:
                txText = getString(R.string.status_sending);
                txColor = R.color.brand;
                break;
            case ModemService.TX_SENT:
                txText = getString(R.string.status_sent);
                txColor = R.color.accent;
                break;
            case ModemService.TX_FAIL:
                txText = getString(R.string.status_fail);
                txColor = R.color.log_error;
                break;
            default:
                txText = "";
                txColor = R.color.log_system;
        }
        textTxState.setText(txText);
        textTxState.setTextColor(ContextCompat.getColor(this, txColor));

        switchDebug.setChecked(st.debugEnabled);
        switchDebugTab.setChecked(st.debugEnabled);
        switchTone.setChecked(st.toneActive);
        switchSetup.setChecked(st.setupMode);

        if (st.baud == 600) radioBaud600.setChecked(true);
        else radioBaud300.setChecked(true);

        if (st.volume >= 0) {
            int progress = ModemProtocol.clampVolume(st.volume) - ModemProtocol.MIN_VOL;
            if (seekVolume.getProgress() != progress) seekVolume.setProgress(progress);
            textVolume.setText(String.valueOf(ModemProtocol.MIN_VOL + seekVolume.getProgress()));
        }

        ((TextView) findViewById(R.id.buttonConnect)).setText(
                st.connected ? R.string.btn_disconnect : R.string.btn_connect);
        if (service.isDataPrefixEnabled() != switchDataPrefix.isChecked()) {
            switchDataPrefix.setChecked(service.isDataPrefixEnabled());
        }
        if (!st.connected) {
            textDeviceStatus.setText("Не подключено");
        } else {
            textDeviceStatus.setText("Подключено: " + st.deviceName);
        }
        suppressUiCallbacks = false;
    }

    @Override
    public void onBackPressed() {
        // Не отключаем службу при сворачивании — соединение живёт в фоне.
        moveTaskToBack(true);
    }

    // ================== ЖУРНАЛ ==================

    private void appendEntry(LogEntry entry) {
        // Терминал: всё, кроме сырого отладочного вывода.
        if (entry.kind != LogEntry.KIND_DEBUG) {
            logAdapter.add(entry);
            logRecycler.scrollToPosition(logAdapter.getItemCount() - 1);
        }
        // Вкладка «Отладка»: сырые строки на проводе (в обе стороны) и отладочный вывод.
        if (entry.wire != null || entry.kind == LogEntry.KIND_DEBUG) {
            rawAdapter.add(entry);
            rawRecycler.scrollToPosition(rawAdapter.getItemCount() - 1);
        }
    }

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    /** Адаптер записей журнала. rawMode=true — моноширинный вывод строк на проводе. */
    private class LogAdapter extends RecyclerView.Adapter<LogAdapter.VH> {
        private static final int COLLAPSED_MAX_LINES = 4;
        private static final int COLLAPSE_MIN_CHARS = 140;

        private final boolean rawMode;
        private final List<LogEntry> items = new ArrayList<>();

        LogAdapter(boolean rawMode) {
            this.rawMode = rawMode;
        }

        void add(LogEntry e) {
            items.add(e);
            notifyItemInserted(items.size() - 1);
        }

        void clear() {
            items.clear();
            notifyDataSetChanged();
        }

        @NonNull
        @Override
        public VH onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
            int layout = rawMode ? R.layout.item_raw_entry : R.layout.item_log_entry;
            View v = LayoutInflater.from(parent.getContext()).inflate(layout, parent, false);
            return new VH(v);
        }

        @Override
        public void onBindViewHolder(@NonNull VH holder, int position) {
            LogEntry e = items.get(position);
            String time = timeFmt.format(new Date(e.timestamp));
            if (rawMode) {
                String arrow = e.outgoing ? "→ " : (e.kind == LogEntry.KIND_DEBUG ? "" : "← ");
                String body = e.kind == LogEntry.KIND_DEBUG && e.wire == null
                        ? e.text
                        : arrow + (e.wire != null ? e.wire : e.text);
                holder.text.setText(time + "  " + body);
                holder.text.setTextColor(colorFor(e));
                return;
            }

            holder.time.setText(time);
            String prefix;
            int color;
            switch (e.kind) {
                case LogEntry.KIND_USER:
                    prefix = "▶ ";
                    color = R.color.log_user;
                    break;
                case LogEntry.KIND_RX:
                    prefix = "◀ RECV: ";
                    color = R.color.log_phone;
                    break;
                case LogEntry.KIND_ERROR:
                    prefix = "⚠ ";
                    color = R.color.log_error;
                    break;
                case LogEntry.KIND_DEBUG:
                    prefix = "";
                    color = R.color.log_debug;
                    break;
                default:
                    prefix = e.kind == LogEntry.KIND_LOCAL ? "" : "· ";
                    color = R.color.log_system;
            }
            holder.body.setText(prefix + e.text);
            holder.body.setTextColor(ContextCompat.getColor(MainActivity.this, color));

            // Длинные записи сворачиваются до 4 строк; тап разворачивает/сворачивает.
            boolean longEntry = e.text.length() > COLLAPSE_MIN_CHARS;
            if (longEntry) {
                holder.body.setMaxLines(e.expanded ? Integer.MAX_VALUE : COLLAPSED_MAX_LINES);
                holder.body.setEllipsize(e.expanded ? null : TextUtils.TruncateAt.END);
                holder.more.setVisibility(View.VISIBLE);
                holder.more.setText(e.expanded
                        ? getString(R.string.collapse)
                        : getString(R.string.show_full, e.text.length()));
                View.OnClickListener toggle = v -> toggleExpand(holder.getBindingAdapterPosition());
                holder.more.setOnClickListener(toggle);
                holder.body.setOnClickListener(toggle);
            } else {
                holder.body.setMaxLines(Integer.MAX_VALUE);
                holder.body.setEllipsize(null);
                holder.more.setVisibility(View.GONE);
                holder.body.setOnClickListener(null);
                holder.more.setOnClickListener(null);
            }

            // Долгое нажатие — копировать / повторить отправку.
            holder.body.setOnLongClickListener(v -> {
                int pos = holder.getBindingAdapterPosition();
                if (pos == RecyclerView.NO_POSITION) return false;
                showEntryMenu(items.get(pos));
                return true;
            });
        }

        private void toggleExpand(int position) {
            if (position < 0 || position >= items.size()) return;
            items.get(position).expanded = !items.get(position).expanded;
            notifyItemChanged(position);
        }

        private void showEntryMenu(LogEntry e) {
            List<String> options = new ArrayList<>();
            options.add(getString(R.string.copy_text));
            if (e.kind == LogEntry.KIND_USER && e.wire != null && service != null) {
                options.add(getString(R.string.resend));
            }
            new AlertDialog.Builder(MainActivity.this)
                    .setTitle(e.text.length() > 60 ? e.text.substring(0, 60) + "…" : e.text)
                    .setItems(options.toArray(new String[0]), (dialog, which) -> {
                        if (which == 0) {
                            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                            if (cm != null) {
                                cm.setPrimaryClip(ClipData.newPlainText("AudioModem", e.text));
                                toast(getString(R.string.copied));
                            }
                        } else if (which == 1 && service != null) {
                            service.sendMessage(e.text);
                        }
                    })
                    .show();
        }

        private int colorFor(LogEntry e) {
            int color;
            switch (e.kind) {
                case LogEntry.KIND_USER:
                    color = R.color.log_user;
                    break;
                case LogEntry.KIND_RX:
                    color = R.color.log_phone;
                    break;
                case LogEntry.KIND_ERROR:
                    color = R.color.log_error;
                    break;
                case LogEntry.KIND_DEBUG:
                    color = R.color.log_debug;
                    break;
                default:
                    color = R.color.log_system;
            }
            return ContextCompat.getColor(MainActivity.this, color);
        }

        @Override
        public int getItemCount() {
            return items.size();
        }

        class VH extends RecyclerView.ViewHolder {
            final TextView time;
            final TextView body;
            final TextView more;
            final TextView text;

            VH(@NonNull View itemView) {
                super(itemView);
                time = itemView.findViewById(R.id.textTime);
                body = itemView.findViewById(R.id.textBody);
                more = itemView.findViewById(R.id.textMore);
                text = itemView.findViewById(R.id.textRaw);
            }
        }
    }
}
