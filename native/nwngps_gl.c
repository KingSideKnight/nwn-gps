/*
 * nwngps_gl.dll - draws the GPS panel inside Neverwinter Nights: EE.
 *
 * Loaded into nwmain.exe at runtime by nwngps/ingame.py (no game files change).
 * It swaps one pointer in nwmain's import table (GDI32!SwapBuffers) for our hook.
 * Each frame the hook copies the latest panel image that Python wrote into the
 * shared memory "nwngps_overlay" onto the screen with a textured quad, saving
 * and restoring all OpenGL state it touches, then calls the real SwapBuffers.
 *
 * Keyboard (v2): the game window is subclassed. Ctrl+Shift+G toggles the panel,
 * Ctrl+Shift+X clears the destination, Ctrl+Shift+M toggles the full-screen map (v3:
 * FLAG_FULLSCREEN scales the image to the window), Ctrl+Shift+F opens the destination picker; while it is open every key goes to
 * the picker (events in the shared-memory ring) and none reaches the game.
 *
 * Unload: Python sets FLAG_UNLOAD; the hook frees its GL objects, puts the
 * original pointers back and the DLL frees itself. If Python stops updating for
 * 3 s the panel is hidden (so a crashed controller never leaves stale output).
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <GL/gl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ---- shared memory layout v2 (keep in sync with nwngps/ingame.py) ---- */
#define DLL_VERSION 8u
#define SHM_NAME L"nwngps_overlay_v3"
#define SHM_MAGIC 0x5350474Eu /* 'NGPS' */
#define MAX_W 2048
#define MAX_H 2048
#define HDR_SIZE 2048
#define SHM_SIZE (HDR_SIZE + MAX_W * MAX_H * 4)
#define FLAG_VISIBLE 1u
#define FLAG_UNLOAD 2u
#define FLAG_FULLSCREEN 4u   /* scale the image to fit the whole game window (Ctrl+Shift+M) */
#define GPS_EV_RING 64

/* events DLL -> Python */
#define EV_TOGGLE 1u   /* Ctrl+Shift+G */
#define EV_OPEN 2u     /* Ctrl+Shift+F: picker opened, keys are now captured */
#define EV_CHAR 3u     /* code = UTF-16 unit typed while capturing */
#define EV_KEY 4u      /* code = virtual key (Up/Down/Enter/Esc/Backspace...) while capturing */
#define EV_CLEAR 5u    /* Ctrl+Shift+X: clear the destination */
#define EV_MOVED 6u    /* panel dropped after a Ctrl+Shift+drag; new anchor/offsets are in the header */
#define EV_FULLMAP 7u  /* Ctrl+Shift+M: toggle the full-screen map */
#define EV_EXPORT 8u   /* Ctrl+Shift+E: export the map database for sharing */
#define EV_IMPORT 9u   /* Ctrl+Shift+I: merge maps waiting in the inbox folder */
#define EV_LABELS 10u  /* Ctrl+Shift+L: pin names on the full map on / off */
#define EV_MAPKEY 11u  /* code = virtual key pressed while the full map is open (Esc, arrows, Home, +/-) */
#define EV_MAPCLICK 12u /* left click (not a drag) on the open full map: code = x | y << 16, window pixels */
#define EV_WINDOW 13u  /* v6, Ctrl+Shift+W: map window (for a second monitor) on / off */
#define EV_PICKCLICK 14u /* v7, left click on the open picker: code = x | y << 16, pixels of the panel image */
#define EV_ROUTE 15u   /* v8, Ctrl+Shift+N: the next route to the destination */
#define PY_STATE_VALID 0x100u /* py_state: Python (v7+) says whether the picker is open (bit 0) */
#define CLICK_SLOP 5    /* pixels the mouse may move between press and release and still be a click */

/* anchors: which screen corner the offsets are measured from */
#define ANCHOR_TR 0u
#define ANCHOR_TL 1u
#define ANCHOR_BR 2u
#define ANCHOR_BL 3u

typedef struct { uint32_t type, code, mods, pad; } ShmEvent;

/* configurable hotkeys (v4), in this order; Python fills the table from settings.json */
#define HK_COUNT 9
#define HK_TABLE1 7      /* entries in the v4 table at offset 1280; later ones live in hotkeys2 */
#define HK_TABLE2 1      /* entries in the v6 table at offset 1376; later ones live in hotkeys3 */
enum { HK_SEARCH, HK_CLEAR, HK_MAP, HK_HIDE, HK_EXPORT, HK_IMPORT, HK_LABELS, HK_WINDOW, HK_ROUTE };
static const uint32_t HK_DEFAULT[HK_COUNT][2] = {{'F', 3}, {'X', 3}, {'M', 3}, {'G', 3}, {'E', 3}, {'I', 3}, {'L', 3},
                                                 {'W', 3}, {'N', 3}};
static const uint32_t HK_EVENT[HK_COUNT] = {EV_OPEN, EV_CLEAR, EV_FULLMAP, EV_TOGGLE, EV_EXPORT, EV_IMPORT, EV_LABELS,
                                            EV_WINDOW, EV_ROUTE};

typedef struct {
    uint32_t magic, version;
    volatile uint32_t seq;     /* seqlock: odd while Python writes */
    uint32_t width, height;
    volatile int32_t off_x, off_y;  /* margins from the anchor corner, pixels (DLL updates while dragging) */
    volatile uint32_t anchor;       /* ANCHOR_TR / TL / BR / BL */
    volatile uint32_t flags;
    volatile uint32_t dll_state; /* 0 unloaded, 1 attached, 2 hooked, 3 drawing, 9 error */
    volatile uint32_t dll_frames;
    volatile uint32_t view_w, view_h;
    volatile uint32_t dll_version;
    volatile uint32_t capturing;  /* 1 while the picker owns the keyboard */
    volatile uint32_t ev_head;    /* total events written; slot = head % GPS_EV_RING */
    char msg[128];
    ShmEvent events[GPS_EV_RING];     /* at offset 192 */
    uint8_t pad[64];                  /* -> offset 1280 */
    uint32_t hotkeys[HK_TABLE1][2];   /* v4: {virtual key, mods: 1 shift, 2 ctrl, 4 alt}; vk 0 = default */
    /* full map open: running totals of mouse drag (pixels) and wheel (WHEEL_DELTA units); Python
       keeps the last values it saw, so nothing is lost however fast the mouse moves */
    volatile int32_t map_drag_x, map_drag_y, map_wheel;   /* at offset 1336 */
    /* v5: dragging the mini map to look around. Totals since the press (pixels); dragging is 1
       while the button is held. Python snaps the view back to you once it's 0. */
    volatile int32_t panel_drag_x, panel_drag_y;          /* at offset 1348 */
    volatile uint32_t panel_dragging;                     /* at offset 1356 */
    /* where the mini map sits inside the panel image (x, y, w, h); Python writes it. w = 0: no
       mini map to drag (old Python), so clicks on the panel go to the game as before */
    volatile uint32_t map_rect[4];                        /* at offset 1360 */
    /* v6: hotkeys added after the v4 table (same format): the map window */
    uint32_t hotkeys2[HK_TABLE2][2];                      /* at offset 1376 */
    /* v7: Python's picker state (PY_STATE_VALID | open) and how many events it had read when it
       wrote it. Once Python has caught up with every event, its word decides whether we keep the
       keyboard, so a picker that stays open after Enter (naming a saved place) or that a click
       closed is followed exactly. 0 = old Python: we decide on Enter / Esc as before. */
    volatile uint32_t py_state, py_ev_seen;               /* at offset 1384 */
    /* v8: hotkeys added after the v6 table (same format): the next route */
    uint32_t hotkeys3[HK_COUNT - HK_TABLE1 - HK_TABLE2][2];   /* at offset 1392 */
} ShmHeader;

/* ---- GL constants / function pointers beyond GL 1.1 ---- */
#define GL_CLAMP_TO_EDGE 0x812F
#define GL_TEXTURE0 0x84C0
#define GL_ACTIVE_TEXTURE 0x84E0
#define GL_CURRENT_PROGRAM 0x8B8D
#define GL_VERTEX_ARRAY_BINDING 0x85B5
#define GL_ARRAY_BUFFER_BINDING 0x8894
#define GL_DRAW_FRAMEBUFFER_BINDING 0x8CA6
#define GL_DRAW_FRAMEBUFFER 0x8CA9
#define GL_PIXEL_UNPACK_BUFFER 0x88EC
#define GL_PIXEL_UNPACK_BUFFER_BINDING 0x88EF
#define GL_UNPACK_ROW_LENGTH 0x0CF2
#define GL_SAMPLER_BINDING 0x8919
#define GL_FRAMEBUFFER_SRGB 0x8DB9
#define GL_BLEND_SRC_RGB 0x80C9
#define GL_BLEND_DST_RGB 0x80C8
#define GL_BLEND_SRC_ALPHA 0x80CB
#define GL_BLEND_DST_ALPHA 0x80CA
#define GL_BLEND_EQUATION_RGB 0x8009
#define GL_BLEND_EQUATION_ALPHA 0x883D
#define GL_FUNC_ADD 0x8006
#define GL_VERTEX_SHADER 0x8B31
#define GL_FRAGMENT_SHADER 0x8B30
#define GL_COMPILE_STATUS 0x8B81
#define GL_LINK_STATUS 0x8B82

typedef char GLchar;
typedef GLuint (APIENTRY *PFN_CreateShader)(GLenum);
typedef void (APIENTRY *PFN_ShaderSource)(GLuint, GLsizei, const GLchar *const *, const GLint *);
typedef void (APIENTRY *PFN_CompileShader)(GLuint);
typedef void (APIENTRY *PFN_GetShaderiv)(GLuint, GLenum, GLint *);
typedef void (APIENTRY *PFN_GetShaderInfoLog)(GLuint, GLsizei, GLsizei *, GLchar *);
typedef GLuint (APIENTRY *PFN_CreateProgram)(void);
typedef void (APIENTRY *PFN_AttachShader)(GLuint, GLuint);
typedef void (APIENTRY *PFN_LinkProgram)(GLuint);
typedef void (APIENTRY *PFN_GetProgramiv)(GLuint, GLenum, GLint *);
typedef void (APIENTRY *PFN_UseProgram)(GLuint);
typedef void (APIENTRY *PFN_DeleteShader)(GLuint);
typedef void (APIENTRY *PFN_DeleteProgram)(GLuint);
typedef GLint (APIENTRY *PFN_GetUniformLocation)(GLuint, const GLchar *);
typedef void (APIENTRY *PFN_Uniform1i)(GLint, GLint);
typedef void (APIENTRY *PFN_Uniform4f)(GLint, GLfloat, GLfloat, GLfloat, GLfloat);
typedef void (APIENTRY *PFN_GenVertexArrays)(GLsizei, GLuint *);
typedef void (APIENTRY *PFN_BindVertexArray)(GLuint);
typedef void (APIENTRY *PFN_DeleteVertexArrays)(GLsizei, const GLuint *);
typedef void (APIENTRY *PFN_BindBuffer)(GLenum, GLuint);
typedef void (APIENTRY *PFN_ActiveTexture)(GLenum);
typedef void (APIENTRY *PFN_BindFramebuffer)(GLenum, GLuint);
typedef void (APIENTRY *PFN_BlendFuncSeparate)(GLenum, GLenum, GLenum, GLenum);
typedef void (APIENTRY *PFN_BlendEquationSeparate)(GLenum, GLenum);
typedef void (APIENTRY *PFN_BindSampler)(GLuint, GLuint);

static struct {
    PFN_CreateShader CreateShader; PFN_ShaderSource ShaderSource; PFN_CompileShader CompileShader;
    PFN_GetShaderiv GetShaderiv; PFN_GetShaderInfoLog GetShaderInfoLog; PFN_CreateProgram CreateProgram;
    PFN_AttachShader AttachShader; PFN_LinkProgram LinkProgram; PFN_GetProgramiv GetProgramiv;
    PFN_UseProgram UseProgram; PFN_DeleteShader DeleteShader; PFN_DeleteProgram DeleteProgram;
    PFN_GetUniformLocation GetUniformLocation; PFN_Uniform1i Uniform1i; PFN_Uniform4f Uniform4f;
    PFN_GenVertexArrays GenVertexArrays; PFN_BindVertexArray BindVertexArray;
    PFN_DeleteVertexArrays DeleteVertexArrays; PFN_BindBuffer BindBuffer; PFN_ActiveTexture ActiveTexture;
    PFN_BindFramebuffer BindFramebuffer; PFN_BlendFuncSeparate BlendFuncSeparate;
    PFN_BlendEquationSeparate BlendEquationSeparate; PFN_BindSampler BindSampler; /* may be NULL */
} gl;

/* ---- module state ---- */
typedef BOOL (WINAPI *PFN_SwapBuffers)(HDC);
static HMODULE g_self;
static PFN_SwapBuffers g_real_swap;
static void **g_iat_slot;
static HANDLE g_map;
static ShmHeader *g_shm;
static uint8_t *g_pixels;           /* local copy, MAX_W*MAX_H*4 */
static uint32_t g_seen_seq = 0, g_tex_w = 0, g_tex_h = 0;
static ULONGLONG g_last_update = 0;
static int g_gl_ready = 0, g_gl_failed = 0, g_unloading = 0;
/* where the panel was last drawn (client coordinates), for hit-testing drags */
static volatile int g_px = -1, g_py = -1, g_vw = 0, g_vh = 0, g_drawn = 0;
static int g_dragging = 0, g_drag_dx = 0, g_drag_dy = 0;
static GLuint g_prog, g_vao, g_tex;
static GLint g_u_rect, g_u_tex;

static void set_msg(const char *m) {
    if (g_shm) { strncpy_s(g_shm->msg, sizeof g_shm->msg, m, _TRUNCATE); }
}

#define LOAD(name) (*(PROC *)&gl.name = wglGetProcAddress("gl" #name))
static int load_gl(void) {
    LOAD(CreateShader); LOAD(ShaderSource); LOAD(CompileShader); LOAD(GetShaderiv); LOAD(GetShaderInfoLog);
    LOAD(CreateProgram); LOAD(AttachShader); LOAD(LinkProgram); LOAD(GetProgramiv); LOAD(UseProgram);
    LOAD(DeleteShader); LOAD(DeleteProgram); LOAD(GetUniformLocation); LOAD(Uniform1i); LOAD(Uniform4f);
    LOAD(GenVertexArrays); LOAD(BindVertexArray); LOAD(DeleteVertexArrays); LOAD(BindBuffer);
    LOAD(ActiveTexture); LOAD(BindFramebuffer); LOAD(BlendFuncSeparate); LOAD(BlendEquationSeparate);
    LOAD(BindSampler);
    return gl.CreateShader && gl.ShaderSource && gl.CompileShader && gl.GetShaderiv && gl.CreateProgram &&
           gl.AttachShader && gl.LinkProgram && gl.GetProgramiv && gl.UseProgram && gl.GetUniformLocation &&
           gl.Uniform1i && gl.Uniform4f && gl.GenVertexArrays && gl.BindVertexArray && gl.BindBuffer &&
           gl.ActiveTexture && gl.BindFramebuffer && gl.BlendFuncSeparate && gl.BlendEquationSeparate &&
           gl.DeleteVertexArrays && gl.DeleteProgram && gl.DeleteShader;
}

/* The quad's corners come from gl_VertexID, so no vertex buffers are needed. */
static const char *VS =
    "#version 150\n"
    "uniform vec4 uRect;\n"                   /* x0, yTop, x1, yBottom in NDC */
    "out vec2 vUV;\n"
    "void main(){ vec2 c = vec2(float(gl_VertexID & 1), float(gl_VertexID >> 1));\n"
    "  vUV = c; gl_Position = vec4(mix(uRect.x, uRect.z, c.x), mix(uRect.y, uRect.w, c.y), 0.0, 1.0); }\n";
static const char *FS =
    "#version 150\n"
    "uniform sampler2D uTex; in vec2 vUV; out vec4 oColor;\n"
    "void main(){ oColor = texture(uTex, vUV); }\n";

static GLuint compile(GLenum type, const char *src) {
    GLuint s = gl.CreateShader(type);
    GLint ok = 0;
    gl.ShaderSource(s, 1, &src, NULL);
    gl.CompileShader(s);
    gl.GetShaderiv(s, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[120] = "shader: ";
        if (gl.GetShaderInfoLog) gl.GetShaderInfoLog(s, 110, NULL, log + 8);
        set_msg(log);
        gl.DeleteShader(s);
        return 0;
    }
    return s;
}

static int init_gl(void) {
    GLuint vs, fs;
    GLint ok = 0, prev_tex = 0;
    if (!load_gl()) { set_msg("missing GL 3.x functions"); return 0; }
    vs = compile(GL_VERTEX_SHADER, VS);
    fs = compile(GL_FRAGMENT_SHADER, FS);
    if (!vs || !fs) return 0;
    g_prog = gl.CreateProgram();
    gl.AttachShader(g_prog, vs);
    gl.AttachShader(g_prog, fs);
    gl.LinkProgram(g_prog);
    gl.DeleteShader(vs);
    gl.DeleteShader(fs);
    gl.GetProgramiv(g_prog, GL_LINK_STATUS, &ok);
    if (!ok) { set_msg("program link failed"); return 0; }
    g_u_rect = gl.GetUniformLocation(g_prog, "uRect");
    g_u_tex = gl.GetUniformLocation(g_prog, "uTex");
    gl.GenVertexArrays(1, &g_vao);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &prev_tex);
    glGenTextures(1, &g_tex);
    glBindTexture(GL_TEXTURE_2D, g_tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glBindTexture(GL_TEXTURE_2D, prev_tex);
    return 1;
}

static void free_gl(void) {
    if (!g_gl_ready) return;
    if (g_tex) glDeleteTextures(1, &g_tex);
    if (g_vao) gl.DeleteVertexArrays(1, &g_vao);
    if (g_prog) gl.DeleteProgram(g_prog);
    g_tex = g_vao = g_prog = 0;
    g_gl_ready = 0;
}

static int open_shm(void) {
    if (g_shm) return 1;
    g_map = OpenFileMappingW(FILE_MAP_READ | FILE_MAP_WRITE, FALSE, SHM_NAME);
    if (!g_map) return 0;
    g_shm = (ShmHeader *)MapViewOfFile(g_map, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, SHM_SIZE);
    if (!g_shm || g_shm->magic != SHM_MAGIC) {
        if (g_shm) UnmapViewOfFile(g_shm);
        CloseHandle(g_map);
        g_shm = NULL; g_map = NULL;
        return 0;
    }
    return 1;
}

/* Copy a consistent frame (seqlock) into g_pixels; returns 1 if a new one was taken. */
static int take_frame(uint32_t *w, uint32_t *h) {
    uint32_t s1 = g_shm->seq, s2;
    if (s1 & 1 || s1 == g_seen_seq) return 0;
    MemoryBarrier();
    *w = g_shm->width; *h = g_shm->height;
    if (*w == 0 || *h == 0 || *w > MAX_W || *h > MAX_H) return 0;
    memcpy(g_pixels, (uint8_t *)g_shm + HDR_SIZE, (size_t)(*w) * (*h) * 4);
    MemoryBarrier();
    s2 = g_shm->seq;
    if (s1 != s2) return 0;
    g_seen_seq = s1;
    return 1;
}

static void draw_panel(HDC hdc) {
    GLint prog, vao, active_tex, tex2d, sampler = 0, fbo, vp[4], unpack_buf, unpack_align, unpack_row;
    GLint bsrc_rgb, bdst_rgb, bsrc_a, bdst_a, beq_rgb, beq_a;
    GLboolean blend, depth, cull, scissor, stencil, srgb, mask[4];
    RECT rc;
    uint32_t w, h, fw = 0, fh = 0;
    int vw, vh, x, y, dw, dh;
    HWND wnd = WindowFromDC(hdc);
    ULONGLONG now = GetTickCount64();

    if (!wnd || !GetClientRect(wnd, &rc)) return;
    vw = rc.right - rc.left; vh = rc.bottom - rc.top;
    g_shm->view_w = vw; g_shm->view_h = vh;
    if (vw <= 0 || vh <= 0) return;

    if (!g_gl_ready) {
        if (g_gl_failed) return;
        if (!init_gl()) { g_gl_failed = 1; g_shm->dll_state = 9; return; }
        g_gl_ready = 1;
    }

    /* ---- save state ---- */
    glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
    glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &vao);
    glGetIntegerv(GL_ACTIVE_TEXTURE, &active_tex);
    gl.ActiveTexture(GL_TEXTURE0);
    glGetIntegerv(GL_TEXTURE_BINDING_2D, &tex2d);
    if (gl.BindSampler) glGetIntegerv(GL_SAMPLER_BINDING, &sampler);
    glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fbo);
    glGetIntegerv(GL_VIEWPORT, vp);
    glGetIntegerv(GL_PIXEL_UNPACK_BUFFER_BINDING, &unpack_buf);
    glGetIntegerv(GL_UNPACK_ALIGNMENT, &unpack_align);
    glGetIntegerv(GL_UNPACK_ROW_LENGTH, &unpack_row);
    glGetIntegerv(GL_BLEND_SRC_RGB, &bsrc_rgb); glGetIntegerv(GL_BLEND_DST_RGB, &bdst_rgb);
    glGetIntegerv(GL_BLEND_SRC_ALPHA, &bsrc_a); glGetIntegerv(GL_BLEND_DST_ALPHA, &bdst_a);
    glGetIntegerv(GL_BLEND_EQUATION_RGB, &beq_rgb); glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &beq_a);
    glGetBooleanv(GL_COLOR_WRITEMASK, mask);
    blend = glIsEnabled(GL_BLEND); depth = glIsEnabled(GL_DEPTH_TEST); cull = glIsEnabled(GL_CULL_FACE);
    scissor = glIsEnabled(GL_SCISSOR_TEST); stencil = glIsEnabled(GL_STENCIL_TEST);
    srgb = glIsEnabled(GL_FRAMEBUFFER_SRGB);

    /* ---- upload a new frame if Python published one ---- */
    glBindTexture(GL_TEXTURE_2D, g_tex);
    gl.BindBuffer(GL_PIXEL_UNPACK_BUFFER, 0);
    glPixelStorei(GL_UNPACK_ALIGNMENT, 4);
    glPixelStorei(GL_UNPACK_ROW_LENGTH, 0);
    if (take_frame(&fw, &fh)) {
        if (fw != g_tex_w || fh != g_tex_h) {
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, fw, fh, 0, GL_RGBA, GL_UNSIGNED_BYTE, g_pixels);
            g_tex_w = fw; g_tex_h = fh;
        } else {
            glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, fw, fh, GL_RGBA, GL_UNSIGNED_BYTE, g_pixels);
        }
        g_last_update = now;
    }

    /* ---- draw (only if visible and Python is alive) ---- */
    w = g_tex_w; h = g_tex_h;
    g_drawn = 0;
    if (w && h && (g_shm->flags & FLAG_VISIBLE) && now - g_last_update < 3000) {
        uint32_t a = g_shm->anchor;
        x = (a == ANCHOR_TL || a == ANCHOR_BL) ? g_shm->off_x : vw - (int)w - g_shm->off_x;
        y = (a == ANCHOR_TL || a == ANCHOR_TR) ? g_shm->off_y : vh - (int)h - g_shm->off_y;
        if (x > vw - (int)w) x = vw - (int)w;   /* keep it on screen after resolution changes */
        if (y > vh - (int)h) y = vh - (int)h;
        if (x < 0) x = 0;
        if (y < 0) y = 0;
        dw = (int)w; dh = (int)h;
        if (g_shm->flags & FLAG_FULLSCREEN) {
            /* fit the whole window, keep the aspect ratio; not draggable in this mode */
            float s = (float)vw / (float)w < (float)vh / (float)h ? (float)vw / (float)w : (float)vh / (float)h;
            dw = (int)(w * s); dh = (int)(h * s);
            x = (vw - dw) / 2; y = (vh - dh) / 2;
        } else {
            g_px = x; g_py = y; g_vw = vw; g_vh = vh; g_drawn = 1;
        }
        gl.BindFramebuffer(GL_DRAW_FRAMEBUFFER, 0);
        glViewport(0, 0, vw, vh);
        glDisable(GL_DEPTH_TEST); glDisable(GL_CULL_FACE); glDisable(GL_SCISSOR_TEST);
        glDisable(GL_STENCIL_TEST); glDisable(GL_FRAMEBUFFER_SRGB);
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
        glEnable(GL_BLEND);
        gl.BlendEquationSeparate(GL_FUNC_ADD, GL_FUNC_ADD);
        gl.BlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
        if (gl.BindSampler) gl.BindSampler(0, 0);
        gl.UseProgram(g_prog);
        gl.Uniform1i(g_u_tex, 0);
        gl.Uniform4f(g_u_rect,
                     2.0f * x / vw - 1.0f, 1.0f - 2.0f * y / vh,
                     2.0f * (x + dw) / vw - 1.0f, 1.0f - 2.0f * (y + dh) / vh);
        gl.BindVertexArray(g_vao);
        glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
        g_shm->dll_state = 3;
    }

    /* ---- restore state ---- */
    gl.BindVertexArray(vao);
    gl.UseProgram(prog);
    if (gl.BindSampler) gl.BindSampler(0, sampler);
    glBindTexture(GL_TEXTURE_2D, tex2d);
    gl.ActiveTexture(active_tex);
    gl.BindFramebuffer(GL_DRAW_FRAMEBUFFER, fbo);
    glViewport(vp[0], vp[1], vp[2], vp[3]);
    gl.BindBuffer(GL_PIXEL_UNPACK_BUFFER, unpack_buf);
    glPixelStorei(GL_UNPACK_ALIGNMENT, unpack_align);
    glPixelStorei(GL_UNPACK_ROW_LENGTH, unpack_row);
    gl.BlendEquationSeparate(beq_rgb, beq_a);
    gl.BlendFuncSeparate(bsrc_rgb, bdst_rgb, bsrc_a, bdst_a);
    glColorMask(mask[0], mask[1], mask[2], mask[3]);
    (blend ? glEnable : glDisable)(GL_BLEND);
    (depth ? glEnable : glDisable)(GL_DEPTH_TEST);
    (cull ? glEnable : glDisable)(GL_CULL_FACE);
    (scissor ? glEnable : glDisable)(GL_SCISSOR_TEST);
    (stencil ? glEnable : glDisable)(GL_STENCIL_TEST);
    (srgb ? glEnable : glDisable)(GL_FRAMEBUFFER_SRGB);
}

/* ---- IAT hook ---- */
static void **find_iat_slot(HMODULE mod, const char *dll, const char *func) {
    uint8_t *base = (uint8_t *)mod;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + ((IMAGE_DOS_HEADER *)base)->e_lfanew);
    IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    IMAGE_IMPORT_DESCRIPTOR *d = (IMAGE_IMPORT_DESCRIPTOR *)(base + dir.VirtualAddress);
    for (; d->Name; d++) {
        IMAGE_THUNK_DATA *names, *iat;
        if (_stricmp((char *)(base + d->Name), dll) != 0 || !d->OriginalFirstThunk) continue;
        names = (IMAGE_THUNK_DATA *)(base + d->OriginalFirstThunk);
        iat = (IMAGE_THUNK_DATA *)(base + d->FirstThunk);
        for (; names->u1.AddressOfData; names++, iat++) {
            if (IMAGE_SNAP_BY_ORDINAL(names->u1.Ordinal)) continue;
            if (strcmp((char *)((IMAGE_IMPORT_BY_NAME *)(base + names->u1.AddressOfData))->Name, func) == 0)
                return (void **)&iat->u1.Function;
        }
    }
    return NULL;
}

static void patch_slot(void **slot, void *value) {
    DWORD old;
    VirtualProtect(slot, sizeof(void *), PAGE_READWRITE, &old);
    InterlockedExchangePointer(slot, value);
    VirtualProtect(slot, sizeof(void *), old, &old);
}

/* ---- keyboard: window subclass for hotkeys and the picker ---- */
static HWND g_wnd;
static WNDPROC g_orig_wndproc;
static volatile LONG g_capturing = 0;
static int g_swallow_char = 0;   /* eat the WM_CHAR that follows a swallowed Enter/Esc/hotkey */
static WPARAM g_swallow_up = 0;  /* eat the key-up of a key the full map took */
static int g_mapdrag = 0, g_mapdrag_x = 0, g_mapdrag_y = 0;   /* dragging the full map */
static int g_mapdown_x = 0, g_mapdown_y = 0, g_mapmoved = 0;  /* where the press was; moved too far to be a click */

static int g_pandrag = 0, g_pandrag_x = 0, g_pandrag_y = 0;  /* dragging the mini map to look around */

static int map_open(void) {
    return g_shm && (g_shm->flags & FLAG_FULLSCREEN) && !g_capturing;
}

/* Is window point (mx, my) on the mini map inside the panel as it was last drawn? */
static int on_minimap(int mx, int my) {
    uint32_t rx = g_shm->map_rect[0], ry = g_shm->map_rect[1], rw = g_shm->map_rect[2], rh = g_shm->map_rect[3];
    if (!g_drawn || g_capturing || !rw || !rh || rx + rw > g_tex_w || ry + rh > g_tex_h) return 0;
    return mx >= g_px + (int)rx && mx < g_px + (int)(rx + rw) && my >= g_py + (int)ry && my < g_py + (int)(ry + rh);
}

static void end_pan(void) {
    g_pandrag = 0;
    if (g_shm) g_shm->panel_dragging = 0;
}

static int map_key(WPARAM k) {
    return k == VK_ESCAPE || k == VK_LEFT || k == VK_RIGHT || k == VK_UP || k == VK_DOWN || k == VK_HOME ||
           k == VK_ADD || k == VK_SUBTRACT || k == VK_OEM_PLUS || k == VK_OEM_MINUS;
}

static void push_event(uint32_t type, uint32_t code) {
    ShmEvent *e;
    uint32_t mods = (GetKeyState(VK_SHIFT) < 0 ? 1u : 0u) | (GetKeyState(VK_CONTROL) < 0 ? 2u : 0u);
    if (!g_shm) return;
    e = &g_shm->events[g_shm->ev_head % GPS_EV_RING];
    e->type = type; e->code = code; e->mods = mods;
    MemoryBarrier();
    g_shm->ev_head++;
}

static void set_capture(int on) {
    g_capturing = on;
    if (g_shm) g_shm->capturing = (uint32_t)on;
}

/* A v7+ Python is running and alive (published a frame in the last 3 s): it decides when the
   picker closes. Otherwise (old or dead Python) we let go of the keyboard on Enter / Esc ourselves,
   so the game can never be left without its keys. */
static int py_drives_capture(void) {
    return g_shm && (g_shm->py_state & PY_STATE_VALID) && GetTickCount64() - g_last_update < 3000;
}

/* Follow Python's picker once it has read every event we sent (until then ours is newer). */
static void sync_capture(void) {
    int want;
    if (!py_drives_capture() || g_shm->py_ev_seen != g_shm->ev_head) {
        if (g_capturing && g_shm && (g_shm->py_state & PY_STATE_VALID) && !py_drives_capture())
            set_capture(0);            /* Python went quiet with the picker open: give the keys back */
        return;
    }
    want = (g_shm->py_state & 1u) != 0;
    if (want != (int)g_capturing) set_capture(want);
}

static int g_pickdown = 0;            /* swallow the button-up of a click the picker took */
static ULONGLONG g_pick_tick = 0;     /* when it was: the second half of a double click is ours too */
static int g_pick_wheel = 0;          /* mouse wheel over the picker, not yet a whole notch */

/* Is window point (mx, my) on the panel as it was last drawn? */
static int on_panel(int mx, int my) {
    return g_drawn && mx >= g_px && mx < g_px + (int)g_tex_w && my >= g_py && my < g_py + (int)g_tex_h;
}

/* Store a top-left position as offsets from the nearest screen corner. */
static void set_position(int x, int y) {
    int w = (int)g_tex_w, hh = (int)g_tex_h, right, bottom;
    if (x > g_vw - w) x = g_vw - w;
    if (y > g_vh - hh) y = g_vh - hh;
    if (x < 0) x = 0;
    if (y < 0) y = 0;
    right = x + w / 2 > g_vw / 2;
    bottom = y + hh / 2 > g_vh / 2;
    g_shm->off_x = right ? g_vw - w - x : x;
    g_shm->off_y = bottom ? g_vh - hh - y : y;
    g_shm->anchor = bottom ? (right ? ANCHOR_BR : ANCHOR_BL) : (right ? ANCHOR_TR : ANCHOR_TL);
}

static LRESULT CALLBACK hooked_wndproc(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
    if (!g_unloading && g_shm) {
        int ctrl = GetKeyState(VK_CONTROL) < 0, shift = GetKeyState(VK_SHIFT) < 0;
        int mx = (int)(short)LOWORD(lp), my = (int)(short)HIWORD(lp);
        sync_capture();
        switch (msg) {
        case WM_LBUTTONDOWN:
            if (ctrl && shift && on_panel(mx, my)) {
                g_dragging = 1;
                g_drag_dx = mx - g_px;
                g_drag_dy = my - g_py;
                SetCapture(h);
                return 0;   /* the game never sees this click */
            }
            if (g_capturing && on_panel(mx, my)) {   /* click a result in the picker */
                push_event(EV_PICKCLICK, (uint32_t)(mx - g_px) | ((uint32_t)(my - g_py) << 16));
                g_pickdown = 1;
                g_pick_tick = GetTickCount64();
                return 0;
            }
            if (!map_open() && on_minimap(mx, my)) {   /* look around on the mini map */
                g_pandrag = 1;
                g_pandrag_x = mx;
                g_pandrag_y = my;
                g_shm->panel_drag_x = 0;
                g_shm->panel_drag_y = 0;
                MemoryBarrier();
                g_shm->panel_dragging = 1;
                SetCapture(h);
                return 0;
            }
            if (map_open()) {                  /* drag the full map around */
                g_mapdrag = 1;
                g_mapdrag_x = g_mapdown_x = mx;
                g_mapdrag_y = g_mapdown_y = my;
                g_mapmoved = 0;
                SetCapture(h);
                return 0;
            }
            break;
        case WM_MOUSEMOVE:
            if (g_dragging) { set_position(mx - g_drag_dx, my - g_drag_dy); return 0; }
            if (g_pandrag) {
                g_shm->panel_drag_x += mx - g_pandrag_x;
                g_shm->panel_drag_y += my - g_pandrag_y;
                g_pandrag_x = mx;
                g_pandrag_y = my;
                return 0;
            }
            if (g_mapdrag) {
                if (abs(mx - g_mapdown_x) > CLICK_SLOP || abs(my - g_mapdown_y) > CLICK_SLOP) g_mapmoved = 1;
                g_shm->map_drag_x += mx - g_mapdrag_x;
                g_shm->map_drag_y += my - g_mapdrag_y;
                g_mapdrag_x = mx;
                g_mapdrag_y = my;
                return 0;
            }
            break;
        case WM_MOUSEWHEEL:
            if (map_open()) { g_shm->map_wheel += GET_WHEEL_DELTA_WPARAM(wp); return 0; }
            if (g_capturing) {                 /* scroll the picker's list (wheel points are screen-relative) */
                POINT pt = {(short)LOWORD(lp), (short)HIWORD(lp)};
                ScreenToClient(h, &pt);
                if (on_panel(pt.x, pt.y)) {
                    g_pick_wheel += GET_WHEEL_DELTA_WPARAM(wp);
                    for (; g_pick_wheel >= WHEEL_DELTA; g_pick_wheel -= WHEEL_DELTA) push_event(EV_KEY, VK_UP);
                    for (; g_pick_wheel <= -WHEEL_DELTA; g_pick_wheel += WHEEL_DELTA) push_event(EV_KEY, VK_DOWN);
                    return 0;
                }
            }
            break;
        case WM_LBUTTONDBLCLK:
            if (on_panel(mx, my) && (g_capturing || GetTickCount64() - g_pick_tick < 600)) {
                /* second click of a double click: a click like any other while the picker is open
                   (Python ignores it if the first one already closed it); never the game's */
                if (g_capturing) push_event(EV_PICKCLICK, (uint32_t)(mx - g_px) | ((uint32_t)(my - g_py) << 16));
                g_pickdown = 1;
                g_pick_tick = GetTickCount64();
                return 0;
            }
            /* fall through */
        case WM_RBUTTONDOWN:
        case WM_RBUTTONUP:
        case WM_RBUTTONDBLCLK:
        case WM_MBUTTONDOWN:
        case WM_MBUTTONUP:
            if (map_open()) return 0;          /* clicks on the map don't walk / act in the game */
            if (g_capturing && on_panel(mx, my)) return 0;   /* nor clicks on the open picker */
            break;
        case WM_LBUTTONUP:
            if (g_pickdown) { g_pickdown = 0; return 0; }
            if (g_pandrag) {                   /* let go: the view snaps back to you */
                end_pan();
                ReleaseCapture();
                return 0;
            }
            if (g_mapdrag) {
                g_mapdrag = 0;
                ReleaseCapture();
                if (!g_mapmoved && map_open() && mx >= 0 && my >= 0 && mx < 65536 && my < 65536)
                    push_event(EV_MAPCLICK, (uint32_t)mx | ((uint32_t)my << 16));   /* a click: go there */
                return 0;
            }
            if (g_dragging) {
                g_dragging = 0;
                ReleaseCapture();
                push_event(EV_MOVED, 0);
                return 0;
            }
            break;
        case WM_CAPTURECHANGED:
            if (g_dragging) { g_dragging = 0; push_event(EV_MOVED, 0); }
            g_mapdrag = 0;
            if (g_pandrag) end_pan();          /* alt-tab etc. mid-drag: snap back too */
            break;
        case WM_KEYDOWN:
        case WM_SYSKEYDOWN:
            if (!g_capturing) {
                uint32_t mods = (shift ? 1u : 0u) | (ctrl ? 2u : 0u) | (GetKeyState(VK_MENU) < 0 ? 4u : 0u);
                int i;
                for (i = 0; i < HK_COUNT; i++) {
                    const uint32_t *hk = i < HK_TABLE1 ? g_shm->hotkeys[i]
                                       : i < HK_TABLE1 + HK_TABLE2 ? g_shm->hotkeys2[i - HK_TABLE1]
                                       : g_shm->hotkeys3[i - HK_TABLE1 - HK_TABLE2];
                    uint32_t vk = hk[0], m = hk[1];
                    if (!vk) { vk = HK_DEFAULT[i][0]; m = HK_DEFAULT[i][1]; }
                    if ((uint32_t)wp == vk && mods == m) {
                        if (i == HK_SEARCH) set_capture(1);   /* picker owns the keyboard from now on */
                        push_event(HK_EVENT[i], 0);
                        g_swallow_char = 1;
                        return 0;
                    }
                }
            }
            if (map_open() && map_key(wp)) {    /* scroll / zoom / close the full map */
                push_event(EV_MAPKEY, (uint32_t)wp);
                g_swallow_char = 1;
                g_swallow_up = wp;
                return 0;
            }
            if (g_capturing) {
                if (wp == VK_RETURN || wp == VK_ESCAPE) {
                    push_event(EV_KEY, (uint32_t)wp);
                    if (!py_drives_capture()) set_capture(0);   /* else Python says if the picker closed */
                    g_swallow_char = 1;
                } else if (wp == VK_UP || wp == VK_DOWN || wp == VK_BACK || wp == VK_DELETE ||
                           wp == VK_PRIOR || wp == VK_NEXT || wp == VK_TAB || wp == VK_HOME || wp == VK_END) {
                    push_event(EV_KEY, (uint32_t)wp);
                }
                return 0;   /* the game never sees keys while the picker is open */
            }
            break;
        case WM_CHAR:
        case WM_SYSCHAR:
            if (g_swallow_char) { g_swallow_char = 0; if (wp < 32) return 0; }
            if (g_capturing) {
                if (wp >= 32 && wp != 127) push_event(EV_CHAR, (uint32_t)wp);
                return 0;
            }
            break;
        case WM_KEYUP:
        case WM_SYSKEYUP:
            if (g_swallow_up && wp == g_swallow_up) { g_swallow_up = 0; return 0; }
            if (g_capturing) return 0;
            break;
        case WM_KILLFOCUS:
            if (g_capturing) { push_event(EV_KEY, VK_ESCAPE); set_capture(0); }  /* alt-tab closes the picker */
            break;
        }
    }
    return CallWindowProcW(g_orig_wndproc, h, msg, wp, lp);
}

static void install_wndproc(HDC hdc) {
    HWND w = WindowFromDC(hdc);
    if (!w || g_wnd) return;
    g_orig_wndproc = (WNDPROC)SetWindowLongPtrW(w, GWLP_WNDPROC, (LONG_PTR)hooked_wndproc);
    if (g_orig_wndproc) g_wnd = w;
}

/* Returns 1 if our window procedure is out of the chain (safe to free the DLL). */
static int remove_wndproc(void) {
    if (!g_wnd) return 1;
    if ((WNDPROC)GetWindowLongPtrW(g_wnd, GWLP_WNDPROC) != hooked_wndproc) return 0;  /* someone chained after us */
    SetWindowLongPtrW(g_wnd, GWLP_WNDPROC, (LONG_PTR)g_orig_wndproc);
    g_wnd = NULL;
    return 1;
}

static DWORD WINAPI unload_thread(LPVOID p) {
    (void)p;
    Sleep(500); /* let any in-flight hook call return */
    FreeLibraryAndExitThread(g_self, 0);
}

static BOOL WINAPI hooked_swap(HDC hdc) {
    if (!g_unloading && (g_shm || open_shm())) {
        g_shm->dll_frames++;
        g_shm->dll_version = DLL_VERSION;
        if (!g_wnd) install_wndproc(hdc);
        if (g_shm->flags & FLAG_UNLOAD) {
            int can_free;
            g_unloading = 1;
            set_capture(0);
            free_gl();
            patch_slot(g_iat_slot, (void *)g_real_swap);
            can_free = remove_wndproc();
            g_shm->dll_state = 0;
            set_msg(can_free ? "unloaded" : "unhooked; staying loaded (window procedure chained)");
            UnmapViewOfFile(g_shm); CloseHandle(g_map);
            g_shm = NULL; g_map = NULL;
            if (can_free) CloseHandle(CreateThread(NULL, 0, unload_thread, NULL, 0, NULL));
        } else {
            __try { draw_panel(hdc); }
            __except (EXCEPTION_EXECUTE_HANDLER) { g_gl_failed = 1; set_msg("exception while drawing"); }
        }
    }
    return g_real_swap(hdc);
}

static DWORD WINAPI init_thread(LPVOID p) {
    (void)p;
    g_pixels = (uint8_t *)VirtualAlloc(NULL, MAX_W * MAX_H * 4, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    g_iat_slot = find_iat_slot(GetModuleHandleW(NULL), "GDI32.dll", "SwapBuffers");
    if (open_shm()) g_shm->dll_state = 1;
    if (!g_iat_slot || !g_pixels) {
        set_msg("SwapBuffers import not found");
        if (g_shm) g_shm->dll_state = 9;
        return 0;
    }
    g_real_swap = (PFN_SwapBuffers)*g_iat_slot;
    patch_slot(g_iat_slot, (void *)hooked_swap);
    if (g_shm) { g_shm->dll_state = 2; set_msg("hooked"); }
    return 0;
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_self = inst;
        DisableThreadLibraryCalls(inst);
        CloseHandle(CreateThread(NULL, 0, init_thread, NULL, 0, NULL));
    } else if (reason == DLL_PROCESS_DETACH && reserved == NULL) {
        /* FreeLibrary without the unload handshake: make sure the game never calls into freed code */
        if (g_iat_slot && g_real_swap && *g_iat_slot == (void *)hooked_swap) patch_slot(g_iat_slot, (void *)g_real_swap);
        remove_wndproc();
        if (g_pixels) VirtualFree(g_pixels, 0, MEM_RELEASE);
    }
    return TRUE;
}
