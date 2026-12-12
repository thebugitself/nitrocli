// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * acer-wmi-gaming.c: Acer Nitro / Predator "AcerGamingFunction" WMI driver
 *
 * Linux port of the hardware side of NitroSense.  Binds the WMI GUID
 * 7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56 (ACPI method WMBH) and exposes:
 *
 *   zone1..zone4         4-zone keyboard static colour      (methods 0x06/0x07)
 *   kb_effect            keyboard lighting effect/brightness (methods 0x14/0x15)
 *   operation_mode       Quiet / Default / Performance      (methods 0x16/0x17, idx 0x0B)
 *   operation_mode_choices                                  (method  0x17, idx 0x0A)
 *   fan_mode             auto / max / custom                (method  0x0E)
 *   cpu_fan_speed        custom fan duty in %               (methods 0x10/0x11, group 1)
 *   gpu_fan_speed        custom fan duty in %               (methods 0x10/0x11, group 4)
 *   hwmon                CPU/GPU/system temperature + CPU/GPU fan RPM (method 0x05)
 *   platform_profile     quiet / balanced / performance (when the kernel has it)
 *
 * Every method id, buffer layout and value below was taken from the WMBH
 * ASL body in the machine's SSDT (OEM ID "ACRSYS", Nitro 5 AN515-58) and
 * cross-checked against the packing done by the decompiled NitroSense.exe
 * (CommonFunction.cs / LightingDynamicUI.xaml.cs / Popup_Lighting.xaml.cs).
 * See docs/REVERSE_ENGINEERING.md.
 *
 * This driver replaces the older acer-wmi-rgb module (same GUID).
 */

#include <linux/acpi.h>
#include <linux/bitops.h>
#include <linux/device.h>
#include <linux/errno.h>
#include <linux/hwmon.h>
#include <linux/kernel.h>
#include <linux/kstrtox.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/sysfs.h>
#include <linux/version.h>
#include <linux/wmi.h>

#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 12, 0)
#include <asm/unaligned.h>
#else
#include <linux/unaligned.h>
#endif

#if IS_REACHABLE(CONFIG_ACPI_PLATFORM_PROFILE) && \
	LINUX_VERSION_CODE >= KERNEL_VERSION(6, 14, 0)
#define ACER_GAMING_PLATFORM_PROFILE 1
#include <linux/platform_profile.h>
#endif

#define ACER_GAMING_GUID "7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56"

/* WMBH method ids (Arg1) */
#define M_GET_SYS_INFO		0x05	/* in {sel, idx}      out {st, lo, hi, ...} */
#define M_SET_ZONE_COLOR	0x06	/* in {zone, r, g, b}  out {st}              */
#define M_GET_ZONE_COLOR	0x07	/* in {zone}           out {st, r, g, b}     */
#define M_SET_FAN_BEHAVIOR	0x0E	/* u64 fan bitmap | per-fan mode bits     */
#define M_SET_FAN_SPEED		0x10	/* in {group, pct}     out {st}              */
#define M_GET_FAN_SPEED		0x11	/* in {group}          out {st, pct}         */
#define M_SET_KB_EFFECT		0x14	/* in {mode,speed,bri,flag,dir,r,g,b}        */
#define M_GET_KB_EFFECT		0x15	/* in {1}  out {st,mode,speed,bri,ff,dir,r,g,b,kles} */
#define M_SET_MISC		0x16	/* in {index, value}   out {st}              */
#define M_GET_MISC		0x17	/* in {index}          out {st, value}       */

/* misc setting indexes (M_SET_MISC / M_GET_MISC) */
#define MISC_SUPPORTED_MODES	0x0A	/* bitmask of operation modes */
#define MISC_OPERATION_MODE	0x0B	/* EC0.OPMS */

/* EC operation modes (EC0.OPMS), as written by NitroSense */
#define OPMODE_QUIET		0
#define OPMODE_DEFAULT		1
#define OPMODE_PERFORMANCE	4
#define OPMODE_TURBO		5
#define OPMODE_ECO		6

/* M_GET_SYS_INFO sensor indexes (System_Health_Information_Index) */
#define SENSOR_CPU_TEMP		0x01
#define SENSOR_CPU_FAN		0x02
#define SENSOR_SYS_TEMP		0x03
#define SENSOR_GPU_FAN		0x06
#define SENSOR_GPU_TEMP		0x0A

/* fan groups (M_SET_FAN_SPEED) and fan bitmap bits (M_SET_FAN_BEHAVIOR) */
#define FAN_GROUP_CPU		1
#define FAN_GROUP_GPU		4
#define FAN_BIT_CPU		0x01
#define FAN_BIT_GPU		0x08
#define FAN_SHIFT_CPU		16
#define FAN_SHIFT_GPU		22

enum fan_mode { FAN_UNKNOWN = 0, FAN_AUTO = 1, FAN_MAX = 2, FAN_CUSTOM = 3 };
static const char *const fan_mode_names[] = { "unknown", "auto", "max", "custom" };

#define ZONES 4
static const u8 zone_sel[ZONES] = { 0x01, 0x02, 0x04, 0x08 };

/* KB effect modes (EC0.KBLE) */
#define KB_STATIC	0
#define KB_BREATHING	1
#define KB_NEON		2
#define KB_WAVE		3
#define KB_SHIFTING	4
#define KB_ZOOM		5
static const char *const kb_mode_names[] = {
	"static", "breathing", "neon", "wave", "shifting", "zoom",
};

struct acer_gaming {
	struct wmi_device *wdev;
	struct mutex lock;		/* serialises WMI calls + cached state */
	u16 sensor_caps;		/* bit (idx-1) set => sensor idx present */
	u8 opmode_choices;		/* bitmask of EC operation modes */
	enum fan_mode fan_mode[2];	/* cached, firmware has no getter */
#ifdef ACER_GAMING_PLATFORM_PROFILE
	struct device *ppdev;
#endif
};

/* ------------------------------------------------------------------------ */
/* WMI plumbing                                                             */
/* ------------------------------------------------------------------------ */

/*
 * Evaluate WMBH(method, in) and copy up to out_len bytes of the returned
 * buffer into out (zero padded).  Returns 0 or -errno.
 */
static int gaming_call(struct acer_gaming *g, u32 method, const void *in,
		       size_t in_len, u8 *out, size_t out_len)
{
	struct acpi_buffer input = { in_len, (void *)in };
	struct acpi_buffer output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	acpi_status status;
	int ret = 0;

	status = wmidev_evaluate_method(g->wdev, 0, method, &input, &output);
	if (ACPI_FAILURE(status))
		return -EIO;

	obj = output.pointer;
	if (!out_len)
		goto free;

	memset(out, 0, out_len);
	if (!obj) {
		ret = -ENODATA;
	} else if (obj->type == ACPI_TYPE_BUFFER) {
		memcpy(out, obj->buffer.pointer,
		       min_t(size_t, out_len, obj->buffer.length));
	} else if (obj->type == ACPI_TYPE_INTEGER) {
		u64 v = obj->integer.value;

		memcpy(out, &v, min_t(size_t, out_len, sizeof(v)));
	} else {
		ret = -EPROTO;
	}
free:
	kfree(obj);
	return ret;
}

/* Calls whose first output byte is a status (0 == OK). */
static int gaming_call_st(struct acer_gaming *g, u32 method, const void *in,
			  size_t in_len, u8 *out, size_t out_len)
{
	u8 tmp[16];
	int ret;

	if (!out) {
		out = tmp;
		out_len = 4;
	}
	ret = gaming_call(g, method, in, in_len, out, out_len);
	if (ret)
		return ret;
	switch (out[0]) {
	case 0:
		return 0;
	case 2:
		return -ERANGE;		/* WMBH: value out of range */
	case 3:
		return -EOPNOTSUPP;	/* WMBH: index not implemented */
	default:
		return -EIO;
	}
}

static int get_misc(struct acer_gaming *g, u8 index, u8 *value)
{
	u8 in[4] = { index };
	u8 out[8];
	int ret;

	ret = gaming_call_st(g, M_GET_MISC, in, sizeof(in), out, sizeof(out));
	if (!ret)
		*value = out[1];
	return ret;
}

static int set_misc(struct acer_gaming *g, u8 index, u8 value)
{
	u8 in[4] = { index, value };

	return gaming_call_st(g, M_SET_MISC, in, sizeof(in), NULL, 0);
}

static int read_sensor(struct acer_gaming *g, u8 idx, long *val)
{
	u8 in[8] = { 0x01, idx };
	u8 out[8];
	int ret;

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_GET_SYS_INFO, in, sizeof(in), out, sizeof(out));
	mutex_unlock(&g->lock);
	if (ret)
		return ret;
	*val = out[1] | (out[2] << 8);
	return 0;
}

/* ------------------------------------------------------------------------ */
/* keyboard: static zone colours                                            */
/* ------------------------------------------------------------------------ */

static int parse_rgb(const char *buf, u8 *r, u8 *g, u8 *b)
{
	unsigned int rr, gg, bb;
	char tail;

	buf = skip_spaces(buf);
	if (*buf == '#')
		buf++;
	if (strlen(buf) < 6)
		return -EINVAL;
	if (sscanf(buf, "%2x%2x%2x%c", &rr, &gg, &bb, &tail) < 3)
		return -EINVAL;
	*r = rr;
	*g = gg;
	*b = bb;
	return 0;
}

static ssize_t zone_show(struct device *dev, int idx, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 in[4] = { zone_sel[idx] };
	u8 out[8];
	int ret;

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_GET_ZONE_COLOR, in, sizeof(in), out, sizeof(out));
	mutex_unlock(&g->lock);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%02x%02x%02x\n", out[1], out[2], out[3]);
}

static ssize_t zone_store(struct device *dev, int idx, const char *buf,
			  size_t count)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 in[10] = { zone_sel[idx] };
	int ret;

	ret = parse_rgb(buf, &in[1], &in[2], &in[3]);
	if (ret)
		return ret;

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_SET_ZONE_COLOR, in, sizeof(in), NULL, 0);
	mutex_unlock(&g->lock);
	return ret ? ret : count;
}

#define ZONE_ATTR(n)							\
static ssize_t zone##n##_show(struct device *dev,			\
			      struct device_attribute *attr, char *buf)	\
{ return zone_show(dev, (n) - 1, buf); }				\
static ssize_t zone##n##_store(struct device *dev,			\
			       struct device_attribute *attr,		\
			       const char *buf, size_t count)		\
{ return zone_store(dev, (n) - 1, buf, count); }			\
static DEVICE_ATTR_RW(zone##n)

ZONE_ATTR(1);
ZONE_ATTR(2);
ZONE_ATTR(3);
ZONE_ATTR(4);

/* ------------------------------------------------------------------------ */
/* keyboard: lighting effect + global brightness                            */
/*                                                                          */
/* read : "<mode> <speed> <brightness> <direction> <rrggbb>"                */
/* write: same format; mode may be a name or number                         */
/*   mode       static|breathing|neon|wave|shifting|zoom (0..5)             */
/*   speed      1..9 (ignored for static)                                   */
/*   brightness 0..100                                                      */
/*   direction  1 = right, 2 = left (wave / shifting), else 0               */
/* ------------------------------------------------------------------------ */

static ssize_t kb_effect_show(struct device *dev,
			      struct device_attribute *attr, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 in[4] = { 0x01 };	/* 1 = keyboard, 2 = light bar */
	u8 out[16];
	const char *name;
	int ret;

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_GET_KB_EFFECT, in, sizeof(in), out, sizeof(out));
	mutex_unlock(&g->lock);
	if (ret)
		return ret;

	name = out[1] < ARRAY_SIZE(kb_mode_names) ? kb_mode_names[out[1]] : "unknown";
	return sysfs_emit(buf, "%s %u %u %u %02x%02x%02x\n", name, out[2],
			  out[3], out[5], out[6], out[7], out[8]);
}

static ssize_t kb_effect_store(struct device *dev,
			       struct device_attribute *attr,
			       const char *buf, size_t count)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	char mode_s[16], color_s[16] = "000000";
	unsigned int speed = 5, bri = 100, dir = 0;
	u8 in[8] = { 0 };
	int mode, n, ret;
	u8 r = 0, gr = 0, b = 0;

	n = sscanf(buf, "%15s %u %u %u %15s", mode_s, &speed, &bri, &dir, color_s);
	if (n < 1)
		return -EINVAL;

	mode = sysfs_match_string(kb_mode_names, mode_s);
	if (mode < 0) {
		if (kstrtoint(mode_s, 0, &mode) || mode < 0 ||
		    mode >= ARRAY_SIZE(kb_mode_names))
			return -EINVAL;
	}
	if (speed > 9 || bri > 100 || dir > 2)
		return -EINVAL;
	if (parse_rgb(color_s, &r, &gr, &b))
		return -EINVAL;

	/* byte layout = NitroSense Set_Dynamic_Keyboard() u64 */
	in[0] = mode;
	in[1] = mode == KB_STATIC ? 0 : (speed ? speed : 1);
	in[2] = bri;
	in[3] = mode == KB_WAVE ? 0x08 : 0x00;
	in[4] = (mode == KB_WAVE || mode == KB_SHIFTING) ? (dir ? dir : 1) : 0;
	if (mode != KB_STATIC && mode != KB_NEON) {
		in[5] = r;
		in[6] = gr;
		in[7] = b;
	}

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_SET_KB_EFFECT, in, sizeof(in), NULL, 0);
	mutex_unlock(&g->lock);
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(kb_effect);

/* ------------------------------------------------------------------------ */
/* operation mode (NitroSense Quiet / Default / Performance)                 */
/* ------------------------------------------------------------------------ */

static const char *opmode_name(u8 m)
{
	switch (m) {
	case OPMODE_QUIET:		return "quiet";
	case OPMODE_DEFAULT:		return "balanced";
	case OPMODE_PERFORMANCE:	return "performance";
	case OPMODE_TURBO:		return "turbo";
	case OPMODE_ECO:		return "eco";
	default:			return NULL;
	}
}

static int opmode_parse(const char *s, u8 *m)
{
	static const struct { const char *n; u8 v; } tbl[] = {
		{ "quiet", OPMODE_QUIET }, { "balanced", OPMODE_DEFAULT },
		{ "default", OPMODE_DEFAULT }, { "performance", OPMODE_PERFORMANCE },
		{ "turbo", OPMODE_TURBO }, { "eco", OPMODE_ECO },
	};
	unsigned int v;
	int i;

	for (i = 0; i < ARRAY_SIZE(tbl); i++) {
		if (sysfs_streq(s, tbl[i].n)) {
			*m = tbl[i].v;
			return 0;
		}
	}
	if (kstrtouint(s, 0, &v) || v > 7)
		return -EINVAL;
	*m = v;
	return 0;
}

static int opmode_get(struct acer_gaming *g, u8 *m)
{
	int ret;

	mutex_lock(&g->lock);
	ret = get_misc(g, MISC_OPERATION_MODE, m);
	mutex_unlock(&g->lock);
	return ret;
}

static int opmode_set(struct acer_gaming *g, u8 m)
{
	int ret;

	if (m > 7 || !(g->opmode_choices & BIT(m)))
		return -EOPNOTSUPP;
	mutex_lock(&g->lock);
	ret = set_misc(g, MISC_OPERATION_MODE, m);
	mutex_unlock(&g->lock);
	return ret;
}

static ssize_t operation_mode_show(struct device *dev,
				   struct device_attribute *attr, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	const char *name;
	u8 m;
	int ret;

	ret = opmode_get(g, &m);
	if (ret)
		return ret;
	name = opmode_name(m);
	return name ? sysfs_emit(buf, "%s\n", name) : sysfs_emit(buf, "%u\n", m);
}

static ssize_t operation_mode_store(struct device *dev,
				    struct device_attribute *attr,
				    const char *buf, size_t count)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 m;
	int ret;

	ret = opmode_parse(buf, &m);
	if (ret)
		return ret;
	ret = opmode_set(g, m);
	if (ret)
		return ret;
#ifdef ACER_GAMING_PLATFORM_PROFILE
	if (g->ppdev)
		platform_profile_notify(g->ppdev);
#endif
	return count;
}
static DEVICE_ATTR_RW(operation_mode);

static ssize_t operation_mode_choices_show(struct device *dev,
					   struct device_attribute *attr,
					   char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	int len = 0, m;

	for (m = 0; m < 8; m++) {
		const char *name = opmode_name(m);

		if (!(g->opmode_choices & BIT(m)) || !name)
			continue;
		len += sysfs_emit_at(buf, len, "%s%s", len ? " " : "", name);
	}
	len += sysfs_emit_at(buf, len, "\n");
	return len;
}
static DEVICE_ATTR_RO(operation_mode_choices);

/* ------------------------------------------------------------------------ */
/* fans                                                                     */
/* ------------------------------------------------------------------------ */

static int fan_behavior_set(struct acer_gaming *g, enum fan_mode cpu,
			    enum fan_mode gpu)
{
	u64 v = 0;
	u8 in[8];
	int ret;

	if (cpu != FAN_UNKNOWN)
		v |= FAN_BIT_CPU | ((u64)cpu << FAN_SHIFT_CPU);
	if (gpu != FAN_UNKNOWN)
		v |= FAN_BIT_GPU | ((u64)gpu << FAN_SHIFT_GPU);
	if (!v)
		return 0;

	put_unaligned_le64(v, in);
	ret = gaming_call_st(g, M_SET_FAN_BEHAVIOR, in, sizeof(in), NULL, 0);
	if (ret)
		return ret;
	if (cpu != FAN_UNKNOWN)
		g->fan_mode[0] = cpu;
	if (gpu != FAN_UNKNOWN)
		g->fan_mode[1] = gpu;
	return 0;
}

/*
 * fan_mode: read "cpu=<mode> gpu=<mode>" (cached; "unknown" until first set)
 * write "auto" | "max" | "custom" (both fans) or "cpu=<m> gpu=<m>".
 */
static ssize_t fan_mode_show(struct device *dev,
			     struct device_attribute *attr, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);

	return sysfs_emit(buf, "cpu=%s gpu=%s\n", fan_mode_names[g->fan_mode[0]],
			  fan_mode_names[g->fan_mode[1]]);
}

static ssize_t fan_mode_store(struct device *dev,
			      struct device_attribute *attr,
			      const char *buf, size_t count)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	enum fan_mode cpu = FAN_UNKNOWN, gpu = FAN_UNKNOWN;
	char a[24], b[24];
	int n, i, ret;

	n = sscanf(buf, "%23s %23s", a, b);
	if (n < 1)
		return -EINVAL;

	for (i = 0; i < n; i++) {
		char *tok = i ? b : a;
		char *val = strchr(tok, '=');
		int m;

		if (val)
			*val++ = '\0';
		m = sysfs_match_string(fan_mode_names, val ? val : tok);
		if (m <= FAN_UNKNOWN)
			return -EINVAL;
		if (!val) {
			cpu = gpu = m;
		} else if (!strcmp(tok, "cpu")) {
			cpu = m;
		} else if (!strcmp(tok, "gpu")) {
			gpu = m;
		} else {
			return -EINVAL;
		}
	}

	mutex_lock(&g->lock);
	ret = fan_behavior_set(g, cpu, gpu);
	mutex_unlock(&g->lock);
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(fan_mode);

static ssize_t fan_speed_show(struct device *dev, u8 group, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 in[4] = { group };
	u8 out[8];
	int ret;

	mutex_lock(&g->lock);
	ret = gaming_call_st(g, M_GET_FAN_SPEED, in, sizeof(in), out, sizeof(out));
	mutex_unlock(&g->lock);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", out[1]);
}

/* Writing a duty switches that fan to custom mode first (as NitroSense). */
static ssize_t fan_speed_store(struct device *dev, u8 group, const char *buf,
			       size_t count)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	int idx = group == FAN_GROUP_CPU ? 0 : 1;
	u8 in[4] = { group };
	unsigned int pct;
	int ret;

	if (kstrtouint(buf, 0, &pct) || pct > 100)
		return -EINVAL;
	in[1] = pct;

	mutex_lock(&g->lock);
	if (g->fan_mode[idx] != FAN_CUSTOM) {
		ret = fan_behavior_set(g, idx ? FAN_UNKNOWN : FAN_CUSTOM,
				       idx ? FAN_CUSTOM : FAN_UNKNOWN);
		if (ret)
			goto out;
	}
	ret = gaming_call_st(g, M_SET_FAN_SPEED, in, sizeof(in), NULL, 0);
out:
	mutex_unlock(&g->lock);
	return ret ? ret : count;
}

static ssize_t cpu_fan_speed_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{ return fan_speed_show(dev, FAN_GROUP_CPU, buf); }
static ssize_t cpu_fan_speed_store(struct device *dev,
				   struct device_attribute *attr,
				   const char *buf, size_t count)
{ return fan_speed_store(dev, FAN_GROUP_CPU, buf, count); }
static DEVICE_ATTR_RW(cpu_fan_speed);

static ssize_t gpu_fan_speed_show(struct device *dev,
				  struct device_attribute *attr, char *buf)
{ return fan_speed_show(dev, FAN_GROUP_GPU, buf); }
static ssize_t gpu_fan_speed_store(struct device *dev,
				   struct device_attribute *attr,
				   const char *buf, size_t count)
{ return fan_speed_store(dev, FAN_GROUP_GPU, buf, count); }
static DEVICE_ATTR_RW(gpu_fan_speed);

/* raw sensor capability bitmap, for diagnostics */
static ssize_t sensor_caps_show(struct device *dev,
				struct device_attribute *attr, char *buf)
{
	struct acer_gaming *g = dev_get_drvdata(dev);

	return sysfs_emit(buf, "0x%04x\n", g->sensor_caps);
}
static DEVICE_ATTR_RO(sensor_caps);

static struct attribute *acer_gaming_attrs[] = {
	&dev_attr_zone1.attr,
	&dev_attr_zone2.attr,
	&dev_attr_zone3.attr,
	&dev_attr_zone4.attr,
	&dev_attr_kb_effect.attr,
	&dev_attr_operation_mode.attr,
	&dev_attr_operation_mode_choices.attr,
	&dev_attr_fan_mode.attr,
	&dev_attr_cpu_fan_speed.attr,
	&dev_attr_gpu_fan_speed.attr,
	&dev_attr_sensor_caps.attr,
	NULL
};

static umode_t acer_gaming_attr_visible(struct kobject *kobj,
					struct attribute *attr, int n)
{
	struct device *dev = kobj_to_dev(kobj);
	struct acer_gaming *g = dev_get_drvdata(dev);

	if ((attr == &dev_attr_operation_mode.attr ||
	     attr == &dev_attr_operation_mode_choices.attr) && !g->opmode_choices)
		return 0;
	return attr->mode;
}

static const struct attribute_group acer_gaming_group = {
	.attrs = acer_gaming_attrs,
	.is_visible = acer_gaming_attr_visible,
};

static const struct attribute_group *acer_gaming_groups[] = {
	&acer_gaming_group,
	NULL
};

/* ------------------------------------------------------------------------ */
/* hwmon                                                                    */
/* ------------------------------------------------------------------------ */

static const u8 temp_sensor[] = { SENSOR_CPU_TEMP, SENSOR_GPU_TEMP, SENSOR_SYS_TEMP };
static const char *const temp_label[] = { "CPU", "GPU", "System" };
static const u8 fan_sensor[] = { SENSOR_CPU_FAN, SENSOR_GPU_FAN };
static const char *const fan_label[] = { "CPU fan", "GPU fan" };

static bool has_sensor(struct acer_gaming *g, u8 idx)
{
	return idx && (g->sensor_caps & BIT(idx - 1));
}

static umode_t hwmon_is_visible(const void *data, enum hwmon_sensor_types type,
				u32 attr, int ch)
{
	struct acer_gaming *g = (struct acer_gaming *)data;

	if (type == hwmon_temp && ch < ARRAY_SIZE(temp_sensor))
		return has_sensor(g, temp_sensor[ch]) ? 0444 : 0;
	if (type == hwmon_fan && ch < ARRAY_SIZE(fan_sensor))
		return has_sensor(g, fan_sensor[ch]) ? 0444 : 0;
	return 0;
}

static int hwmon_read(struct device *dev, enum hwmon_sensor_types type,
		      u32 attr, int ch, long *val)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	int ret;

	switch (type) {
	case hwmon_temp:
		ret = read_sensor(g, temp_sensor[ch], val);
		if (!ret)
			*val *= 1000;	/* EC reports whole degrees C */
		return ret;
	case hwmon_fan:
		return read_sensor(g, fan_sensor[ch], val);
	default:
		return -EOPNOTSUPP;
	}
}

static int hwmon_read_string(struct device *dev, enum hwmon_sensor_types type,
			     u32 attr, int ch, const char **str)
{
	if (type == hwmon_temp)
		*str = temp_label[ch];
	else if (type == hwmon_fan)
		*str = fan_label[ch];
	else
		return -EOPNOTSUPP;
	return 0;
}

static const struct hwmon_ops acer_gaming_hwmon_ops = {
	.is_visible = hwmon_is_visible,
	.read = hwmon_read,
	.read_string = hwmon_read_string,
};

static const struct hwmon_channel_info *const acer_gaming_hwmon_info[] = {
	HWMON_CHANNEL_INFO(temp, HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL,
			   HWMON_T_INPUT | HWMON_T_LABEL),
	HWMON_CHANNEL_INFO(fan, HWMON_F_INPUT | HWMON_F_LABEL,
			   HWMON_F_INPUT | HWMON_F_LABEL),
	NULL
};

static const struct hwmon_chip_info acer_gaming_chip_info = {
	.ops = &acer_gaming_hwmon_ops,
	.info = acer_gaming_hwmon_info,
};

/* ------------------------------------------------------------------------ */
/* platform_profile                                                         */
/* ------------------------------------------------------------------------ */

#ifdef ACER_GAMING_PLATFORM_PROFILE
static const struct {
	u8 opmode;
	enum platform_profile_option profile;
} pp_map[] = {
	{ OPMODE_ECO,		PLATFORM_PROFILE_LOW_POWER },
	{ OPMODE_QUIET,		PLATFORM_PROFILE_QUIET },
	{ OPMODE_DEFAULT,	PLATFORM_PROFILE_BALANCED },
	{ OPMODE_PERFORMANCE,	PLATFORM_PROFILE_PERFORMANCE },
	{ OPMODE_TURBO,		PLATFORM_PROFILE_MAX_POWER },
};

static int pp_probe(void *drvdata, unsigned long *choices)
{
	struct acer_gaming *g = drvdata;
	int i;

	for (i = 0; i < ARRAY_SIZE(pp_map); i++)
		if (g->opmode_choices & BIT(pp_map[i].opmode))
			set_bit(pp_map[i].profile, choices);
	return 0;
}

static int pp_get(struct device *dev, enum platform_profile_option *profile)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	u8 m;
	int i, ret;

	ret = opmode_get(g, &m);
	if (ret)
		return ret;
	for (i = 0; i < ARRAY_SIZE(pp_map); i++) {
		if (pp_map[i].opmode == m) {
			*profile = pp_map[i].profile;
			return 0;
		}
	}
	*profile = PLATFORM_PROFILE_CUSTOM;
	return 0;
}

static int pp_set(struct device *dev, enum platform_profile_option profile)
{
	struct acer_gaming *g = dev_get_drvdata(dev);
	int i;

	for (i = 0; i < ARRAY_SIZE(pp_map); i++)
		if (pp_map[i].profile == profile)
			return opmode_set(g, pp_map[i].opmode);
	return -EOPNOTSUPP;
}

static const struct platform_profile_ops acer_gaming_pp_ops = {
	.probe = pp_probe,
	.profile_get = pp_get,
	.profile_set = pp_set,
};
#endif

/* ------------------------------------------------------------------------ */
/* probe                                                                    */
/* ------------------------------------------------------------------------ */

static void acer_gaming_detect(struct acer_gaming *g)
{
	u8 in[8] = { 0x00 };	/* selector 0: sensor capability bitmap */
	u8 out[8];
	u8 v;

	if (!gaming_call_st(g, M_GET_SYS_INFO, in, sizeof(in), out, sizeof(out)))
		g->sensor_caps = out[3] | (out[4] << 8);

	if (!get_misc(g, MISC_SUPPORTED_MODES, &v) && v != 0xFF)
		g->opmode_choices = v;

	dev_info(&g->wdev->dev, "sensor caps 0x%04x, operation modes 0x%02x\n",
		 g->sensor_caps, g->opmode_choices);
}

static int acer_gaming_probe(struct wmi_device *wdev, const void *context)
{
	struct device *hwdev;
	struct acer_gaming *g;

	g = devm_kzalloc(&wdev->dev, sizeof(*g), GFP_KERNEL);
	if (!g)
		return -ENOMEM;
	g->wdev = wdev;
	mutex_init(&g->lock);
	dev_set_drvdata(&wdev->dev, g);

	acer_gaming_detect(g);

	if (g->sensor_caps) {
		hwdev = devm_hwmon_device_register_with_info(&wdev->dev,
				"acer_nitro", g, &acer_gaming_chip_info, NULL);
		if (IS_ERR(hwdev))
			dev_warn(&wdev->dev, "hwmon registration failed: %ld\n",
				 PTR_ERR(hwdev));
	}

#ifdef ACER_GAMING_PLATFORM_PROFILE
	if (g->opmode_choices) {
		g->ppdev = devm_platform_profile_register(&wdev->dev,
				"acer-nitro", g, &acer_gaming_pp_ops);
		if (IS_ERR(g->ppdev)) {
			dev_warn(&wdev->dev, "platform_profile registration failed: %ld\n",
				 PTR_ERR(g->ppdev));
			g->ppdev = NULL;
		}
	}
#endif
	return 0;
}

static const struct wmi_device_id acer_gaming_id_table[] = {
	{ .guid_string = ACER_GAMING_GUID },
	{ }
};
MODULE_DEVICE_TABLE(wmi, acer_gaming_id_table);

static struct wmi_driver acer_gaming_driver = {
	.driver = {
		.name = "acer-wmi-gaming",
		.dev_groups = acer_gaming_groups,
	},
	.id_table = acer_gaming_id_table,
	.probe = acer_gaming_probe,
	.no_singleton = true,
};
module_wmi_driver(acer_gaming_driver);

MODULE_DESCRIPTION("Acer Nitro/Predator gaming WMI driver (RGB, effects, fans, sensors, profile)");
MODULE_AUTHOR("nitroctl contributors (reverse engineered from AN515-58 firmware)");
MODULE_LICENSE("GPL");
