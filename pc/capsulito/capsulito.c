/* Capsulito en el proyector: un programita sin ventanas de consola.
 * - Levanta el puente con el panel (amigo_pc.py, con pythonw, sin ventana).
 * - Abre la cara (solo los ojitos) a pantalla completa en la pantalla del proyector.
 * - Aparece como "capsulito" en el Administrador de tareas: si lo finalizás, se cierra todo (cara y puente).
 * Configuración opcional en capsulito.txt, al lado del .exe:
 *   PANEL=http://192.168.0.12:8080
 *   PROYECTOR=arriba      (arriba, derecha, izquierda o abajo: dónde está el proyector en Configuración de pantalla)
 * Con --inicio espera 15 segundos antes de arrancar (lo usa el acceso de Inicio de Windows).
 * Compilar: x86_64-w64-mingw32-gcc -municode -mwindows -O2 capsulito.c capsulito.res -o capsulito.exe
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <wchar.h>
#include <stdio.h>

static wchar_t dir[MAX_PATH], panel[512] = L"http://192.168.0.12:8080", donde[32] = L"arriba";
static HANDLE trabajo;

static void leer_config(void) {
    wchar_t ruta[MAX_PATH];
    swprintf(ruta, MAX_PATH, L"%ls\\capsulito.txt", dir);
    FILE *f = _wfopen(ruta, L"r, ccs=UTF-8");
    if (!f) return;
    wchar_t linea[600];
    while (fgetws(linea, 600, f)) {
        wchar_t *fin = linea + wcslen(linea);
        while (fin > linea && (fin[-1] == L'\n' || fin[-1] == L'\r' || fin[-1] == L' ')) *--fin = 0;
        if (!wcsncmp(linea, L"PANEL=", 6)) wcsncpy(panel, linea + 6, 511);
        else if (!wcsncmp(linea, L"PROYECTOR=", 10)) wcsncpy(donde, linea + 10, 31);
    }
    fclose(f);
}

/* Arranca un programa adentro del "trabajo": si capsulito se cierra, Windows cierra también todo lo que arrancó. */
static HANDLE arrancar(const wchar_t *exe, wchar_t *linea) {
    STARTUPINFOW si = { sizeof si };
    PROCESS_INFORMATION pi;
    if (!CreateProcessW(exe, linea, NULL, NULL, FALSE, CREATE_SUSPENDED | CREATE_NO_WINDOW, NULL, dir, &si, &pi))
        return NULL;
    AssignProcessToJobObject(trabajo, pi.hProcess);
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);
    return pi.hProcess;
}

static RECT elegida; static int hay = 0;
static BOOL CALLBACK cada_pantalla(HMONITOR m, HDC dc, LPRECT r, LPARAM p) {
    (void)m; (void)dc; (void)p;
    int mejor = !hay;
    if (!mejor) {
        if (!wcscmp(donde, L"derecha")) mejor = r->right > elegida.right;
        else if (!wcscmp(donde, L"izquierda")) mejor = r->left < elegida.left;
        else if (!wcscmp(donde, L"abajo")) mejor = r->bottom > elegida.bottom;
        else mejor = r->top < elegida.top;   /* arriba */
    }
    if (mejor) { elegida = *r; hay = 1; }
    return TRUE;
}

static BOOL CALLBACK cerrar_cara_vieja(HWND w, LPARAM p) {
    (void)p;
    wchar_t t[128];
    if (GetWindowTextW(w, t, 128) && wcsstr(t, L"Licenciado Capsulito") && IsWindowVisible(w))
        PostMessageW(w, WM_CLOSE, 0, 0);
    return TRUE;
}
static BOOL CALLBACK hay_cara(HWND w, LPARAM p) {
    wchar_t t[128];
    if (IsWindowVisible(w) && GetWindowTextW(w, t, 128) && wcsstr(t, L"Licenciado Capsulito")) { *(int *)p = 1; return FALSE; }
    return TRUE;
}

static int buscar_navegador(wchar_t *ruta) {
    const wchar_t *vars[] = { L"ProgramFiles", L"ProgramFiles(x86)", L"LocalAppData", L"ProgramFiles(x86)", L"ProgramFiles" };
    const wchar_t *colas[] = { L"Google\\Chrome\\Application\\chrome.exe", L"Google\\Chrome\\Application\\chrome.exe",
                               L"Google\\Chrome\\Application\\chrome.exe", L"Microsoft\\Edge\\Application\\msedge.exe",
                               L"Microsoft\\Edge\\Application\\msedge.exe" };
    for (int i = 0; i < 5; i++) {
        wchar_t base[MAX_PATH];
        if (!GetEnvironmentVariableW(vars[i], base, MAX_PATH)) continue;
        swprintf(ruta, MAX_PATH, L"%ls\\%ls", base, colas[i]);
        if (GetFileAttributesW(ruta) != INVALID_FILE_ATTRIBUTES) return 1;
    }
    return 0;
}

int WINAPI wWinMain(HINSTANCE a, HINSTANCE b, LPWSTR args, int d) {
    (void)a; (void)b; (void)d;
    CreateMutexW(NULL, TRUE, L"Local\\Capsulito-proyector");
    if (GetLastError() == ERROR_ALREADY_EXISTS) return 0;   /* ya estaba abierto */
    SetProcessDPIAware();
    if (args && wcsstr(args, L"--inicio")) Sleep(15000);   /* al prender la PC: que Windows vea el proyector y la red */

    GetModuleFileNameW(NULL, dir, MAX_PATH);
    *wcsrchr(dir, L'\\') = 0;
    leer_config();

    trabajo = CreateJobObjectW(NULL, NULL);
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION lim = { 0 };
    lim.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    SetInformationJobObject(trabajo, JobObjectExtendedLimitInformation, &lim, sizeof lim);

    /* 1. El puente con el panel */
    wchar_t linea[2048];
    swprintf(linea, 2048, L"pythonw \"%ls\\amigo_pc.py\" --panel %ls --sin-abrir", dir, panel);
    if (!arrancar(NULL, linea)) {
        swprintf(linea, 2048, L"pyw \"%ls\\amigo_pc.py\" --panel %ls --sin-abrir", dir, panel);
        arrancar(NULL, linea);
    }

    /* 2. Cierra una cara que haya quedado abierta de antes */
    EnumWindows(cerrar_cara_vieja, 0);
    Sleep(3000);

    /* 3. La pantalla del proyector: un punto en su centro, con una ventanita que entra entera ahí */
    EnumDisplayMonitors(NULL, NULL, cada_pantalla, 0);
    int x = hay ? (elegida.left + elegida.right) / 2 - 200 : 2100;
    int y = hay ? (elegida.top + elegida.bottom) / 2 - 150 : 300;

    /* 4. La cara, a pantalla completa, que no se duerma y que pueda hacer ruiditos sin clic */
    wchar_t nav[MAX_PATH], datos[MAX_PATH];
    if (!buscar_navegador(nav)) {
        MessageBoxW(NULL, L"No encontré Chrome ni Edge.", L"Capsulito", MB_ICONERROR);
        return 1;
    }
    GetEnvironmentVariableW(L"LocalAppData", datos, MAX_PATH);
    swprintf(linea, 2048,
             L"\"%ls\" --user-data-dir=\"%ls\\capsulito-proyector\" --no-first-run --no-default-browser-check --kiosk"
             L" --window-position=%d,%d --window-size=400,300 --autoplay-policy=no-user-gesture-required"
             L" --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows"
             L" --disable-session-crashed-bubble --hide-crash-restore-bubble"
             L" \"http://localhost:8070/amigo/?panel&pantalla=pc&kiosko&proyector\"",
             nav, datos, x, y);
    HANDLE cara = arrancar(nav, linea);

    /* 5. Se queda mientras la cara esté abierta. Si la cerrás (Alt+F4), capsulito también se cierra. */
    Sleep(8000);
    for (;;) {
        int abierta = 0;
        EnumWindows(hay_cara, (LPARAM)&abierta);
        if (!abierta && (!cara || WaitForSingleObject(cara, 0) == WAIT_OBJECT_0)) break;
        Sleep(2000);
    }
    return 0;   /* al salir, Windows cierra el puente y el navegador de la cara */
}
