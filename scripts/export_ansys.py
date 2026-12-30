"""Экспорт материалов MaterialLib в XML ANSYS Workbench Engineering Data."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple, Optional
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]


value = None  # None — все материалы; N — первые N JSON-файлов по имени.
separate_files = False  # False — общий XML; True — один XML на материал.
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "ansys_export"


class ExportOptions(NamedTuple):
    strength_category: Optional[str] = None
    poisson_ratio: Optional[Decimal] = None
    reference_temperature: Optional[Decimal] = None
    cte_definition: str = "secant"
    cte_unit_1c: str = "micro"
    overwrite: bool = False


options = ExportOptions()

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.models.material import Material  # noqa: E402


VERSION = "21.2.0.240"
CONSTANT_TEMPERATURE = Decimal("7.88860905221012e-31")  # обозначение ANSYS для константы
TEMPERATURE = "Temperature"
OPTIONS = "Options Variable"
FIELD_VARIABLE = "Field Variable"
CTE = "Coefficient of Thermal Expansion"
REFERENCE = "Zero-Thermal-Strain Reference Temperature"
MATERIAL_PROPERTY = "Material Property"
ELASTICITY = "Elasticity"
YOUNG = "Young's Modulus"
POISSON = "Poisson's Ratio"
BULK = "Bulk Modulus"
SHEAR = "Shear Modulus"
YIELD = "Tensile Yield Strength"
ULTIMATE = "Tensile Ultimate Strength"
DENSITY = "Density"
HEAT = "Specific Heat"
CONDUCTIVITY = "Thermal Conductivity"

STRESS_FACTORS = {
    "па": "1", "pa": "1", "кпа": "1000", "kpa": "1000",
    "мпа": "1e6", "mpa": "1e6", "гпа": "1e9", "gpa": "1e9",
    "кгс/мм2": "9806650", "кгс/см2": "98066.5", "n/mm2": "1e6",
}
UNIT_FACTORS = {
    "modulus_elasticity": STRESS_FACTORS,
    "yield_strength": STRESS_FACTORS,
    "tensile_strength": STRESS_FACTORS,
    "poisson_ratio": {"": "1", "-": "1", "1": "1", "%": "0.01"},
    "density": {"кг/м3": "1", "kg/m3": "1", "г/см3": "1000", "т/м3": "1000"},
    "coefficient_linear_expansion": {
        "1/c": "1e-6",  # в MaterialLib под этой меткой хранятся значения в 10⁻⁶/°C
        "1/°c": "1e-6",
        "10^-6/c": "1e-6", "10^-6/k": "1e-6", "мк/c": "1e-6",
        "1/k": "1", "1/f": "1.8", "10^-6/f": "1.8e-6",
    },
    "specific_heat": {
        "дж/(кг*c)": "1", "дж/(кг*k)": "1", "j/(kg*c)": "1", "j/(kg*k)": "1",
        "кдж/(кг*c)": "1000", "кдж/(кг*k)": "1000", "ккал/(кг*c)": "4186.8",
    },
    "coefficient_thermal_conductivity": {
        "вт/(м*c)": "1", "вт/(м*k)": "1", "w/(m*c)": "1", "w/(m*k)": "1",
        "ккал/(ч*м*c)": "1.163",
    },
}

STRESS = ("Stress", (("Pa", 1),))
TEMP_UNITS = ("Temperature", (("C", 1),))
PARAMETER_UNITS = dict.fromkeys((OPTIONS, MATERIAL_PROPERTY, POISSON))
PARAMETER_UNITS.update(dict.fromkeys((YOUNG, BULK, SHEAR, YIELD, ULTIMATE), STRESS))
PARAMETER_UNITS.update({
    TEMPERATURE: TEMP_UNITS,
    REFERENCE: TEMP_UNITS,
    DENSITY: ("Density", (("kg", 1), ("m", -3))),
    CTE: ("InvTemp1", (("C", -1),)),
    HEAT: ("Specific Heat Capacity", (("J", 1), ("kg", -1), ("C", -1))),
    CONDUCTIVITY: ("Thermal Conductivity", (("W", 1), ("m", -1), ("C", -1))),
})


def number(value):
    try:
        result = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"нечисловое значение: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"не конечное число: {value!r}")
    return result


def format_number(value):
    if not value:
        return "0"
    if -4 <= value.adjusted() < 15:
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    mantissa, exponent = format(value, "e").split("e")
    return f"{mantissa.rstrip('0').rstrip('.') if '.' in mantissa else mantissa}e{int(exponent)}"


def unit_key(unit):
    if not isinstance(unit, str):
        raise ValueError(f"единица измерения должна быть строкой: {unit!r}")
    unit = re.sub(r"\s+", "", unit.casefold()).translate(str.maketrans({
        "²": "2", "³": "3", "°": "", "·": "*", "∙": "*",
    }))
    return re.sub(r"(?<![а-яa-z])[ск](?![а-яa-z])", lambda m: {"с": "c", "к": "k"}[m[0]], unit)


def read_series(data, key, *, literal_cte=False):
    """Возвращает пары (°C, значение) в единицах ANSYS; None вместо T у константы."""
    if not data:
        return []
    pairs = data.get("temperature_value_pairs")
    if pairs is None or pairs == []:
        if data.get("value") is None:
            return []
        pairs = [(None, data["value"])]
    elif not isinstance(pairs, list):
        raise ValueError("temperature_value_pairs должен быть списком пар")

    unit = data.get("value_unit") or data.get("property_unit") or ""
    normalized = unit_key(unit)
    factor = UNIT_FACTORS[key].get(normalized)
    if key == "coefficient_linear_expansion" and literal_cte and normalized == "1/c":
        factor = "1"
    if factor is None:
        raise ValueError(f"неизвестная или отсутствующая единица: {unit!r}")

    values = {}
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"ожидалась пара [температура, значение]: {pair!r}")
        temp, value = pair
        temp = None if temp is None else number(temp)
        if temp is not None and temp < Decimal("-273.15"):
            raise ValueError(f"температура ниже абсолютного нуля: {temp} °C")
        value = number(value) * Decimal(factor)
        if key == "poisson_ratio" and not -1 < value < Decimal("0.5"):
            raise ValueError("коэффициент Пуассона для изотропной упругости должен быть в (-1, 0.5)")
        if key == "modulus_elasticity" and value <= 0:
            raise ValueError("модуль Юнга должен быть положительным")
        if temp in values and values[temp] != value:
            raise ValueError(f"разные значения при одной температуре ({temp})")
        values[temp] = value
    if None in values and len(values) > 1:
        raise ValueError("в одной таблице есть строки с температурой и без неё")
    return sorted(values.items())


def sub(parent, tag, text=None, **attrs):
    element = ET.SubElement(parent, tag, attrs)
    element.text = text
    return element


def qualifier(element, name, value):
    sub(element, "Qualifier", value, name=name)


class EngineeringData:
    """Одна библиотека с общим набором определений Metadata."""

    def __init__(self):
        self.root = ET.Element("EngineeringData", {
            "version": VERSION,
            "versiondate": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
        })
        sub(self.root, "Notes", " ")
        self.doc = sub(sub(self.root, "Materials"), "MatML_Doc")
        self.properties = {}
        self.parameters = {}

    def parameter(self, prop, name, values, variable_type="Dependent", **qualifiers):
        param_id = self.parameters.setdefault(name, f"pa{len(self.parameters)}")
        is_text = isinstance(values, str)
        param = sub(prop, "ParameterValue", parameter=param_id, format="string" if is_text else "float")
        if is_text:
            sub(param, "Data", values)
        else:
            sub(param, "Data", ",".join(map(format_number, values)))
            qualifier(param, "Variable Type", ",".join([variable_type] * len(values)))
            qualifier(param, "Localized Name", name)
        for key, value in qualifiers.items():
            qualifier(param, key, value)

    def property(self, bulk, name, localized_name=None, **qualifiers):
        prop_id = self.properties.setdefault(name, f"pr{len(self.properties)}")
        prop = sub(bulk, "PropertyData", property=prop_id)
        sub(prop, "Data", "-", format="string")
        for key, value in qualifiers.items():
            qualifier(prop, key, value)
        qualifier(prop, "Localized Name", localized_name or name)
        return prop

    def table(self, bulk, name, columns, temperatures, *, localized_name=None,
              temperature_compatible=True, **qualifiers):
        has_temperatures = temperatures != [None]
        use_temperature = has_temperatures or temperature_compatible
        if use_temperature:
            qualifiers["Field Variable Compatible"] = TEMPERATURE
        prop = self.property(bulk, name, localized_name, **qualifiers)
        if use_temperature:
            self.parameter(prop, OPTIONS, "Interpolation Options", **{
                "AlgorithmType": "Linear Multivariate", "Normalized": "True", "Cached": "True",
                "BETA": "AlgorithmType$$Linear Multivariate (CGAL)$$EngineeringData.CGAL",
                "Localized Name": "Interpolation Options",
            })
        constant_strength = not has_temperatures and name in (YIELD, ULTIMATE)
        if constant_strength:
            if len(columns) != 1 or len(next(iter(columns.values()))) != 1:
                raise ValueError(f"у постоянного свойства {name} ожидалось одно значение")
            prop.find("Data").set("format", "float")
            prop.find("Data").text = format_number(next(iter(columns.values()))[0])
            qualifier(prop, "Variable Type", "Dependent")
        else:
            for param, values in columns.items():
                self.parameter(prop, param, values)
        if use_temperature:
            self.parameter(prop, TEMPERATURE, temperatures if has_temperatures else [CONSTANT_TEMPERATURE],
                           "Independent", **{
                               "Field Variable": TEMPERATURE, "Default Data": "22",
                               "Upper Limit": "Program Controlled", "Lower Limit": "Program Controlled",
                               "Field Units": "C",
                           })
        return use_temperature

    def add_material(self, name, description, series, elasticity, reference, cte_definition):
        bulk = sub(sub(self.doc, "Material"), "BulkDetails")
        sub(bulk, "Name", name)
        if description:
            sub(bulk, "Description", description)

        field_used = False
        for key, name, localized, quals in (
            ("density", DENSITY, DENSITY, {}),
            ("yield_strength", YIELD, YIELD, {}),
            ("tensile_strength", ULTIMATE, ULTIMATE, {}),
            ("coefficient_linear_expansion", CTE, f"Isotropic {cte_definition.title()} Coefficient of Thermal Expansion",
             {"Definition": cte_definition.title(), "Behavior": "Isotropic"}),
            ("specific_heat", HEAT, "Specific Heat Constant Pressure",
             {"Definition": "Constant Pressure", "Symbol": "Cᵨ"}),
            ("coefficient_thermal_conductivity", CONDUCTIVITY, "Isotropic Thermal Conductivity",
             {"Behavior": "Isotropic"}),
        ):
            pairs = series.get(key)
            if not pairs:
                continue
            temperatures, values = zip(*pairs)
            field_used |= self.table(bulk, name, {name: values}, list(temperatures),
                                     localized_name=localized,
                                     temperature_compatible=name not in (YIELD, ULTIMATE), **quals)
            if key == "coefficient_linear_expansion" and reference is not None and cte_definition == "secant":
                prop = self.property(bulk, REFERENCE, f"Isotropic {REFERENCE} Secant",
                                     Definition="Secant", Behavior="Isotropic")
                self.parameter(prop, REFERENCE, [reference])
                self.parameter(prop, MATERIAL_PROPERTY, CTE)

        if elasticity:
            temperatures, columns = elasticity
            field_used |= self.table(bulk, ELASTICITY, columns, temperatures,
                                     localized_name="Isotropic Elasticity", Behavior="Isotropic",
                                     **{"Derive from": "Young's Modulus and Poisson's Ratio"})
        if field_used:
            self.property(bulk, FIELD_VARIABLE, Temperature="Temperature:TEMP")

    def to_bytes(self):
        metadata = sub(self.doc, "Metadata")
        for name, param_id in self.parameters.items():
            detail = sub(metadata, "ParameterDetails", id=param_id)
            sub(detail, "Name", name)
            units = PARAMETER_UNITS[name]
            if units is None:
                sub(detail, "Unitless")
            else:
                unit_group, parts = units
                units_element = sub(detail, "Units", name=unit_group)
                for unit, power in parts:
                    sub(sub(units_element, "Unit", **({"power": str(power)} if power != 1 else {})),
                        "Name", unit)
        for name, prop_id in self.properties.items():
            detail = sub(metadata, "PropertyDetails", id=prop_id)
            sub(detail, "Unitless")
            sub(detail, "Name", name)

        # Отступы без зависимости от ET.indent (Python 3.9+).
        def indent(element, level=0):
            children = list(element)
            if children:
                element.text = "\n" + "  " * (level + 1)
                for child in children:
                    indent(child, level + 1)
                    child.tail = element.text
                children[-1].tail = "\n" + "  " * level

        indent(self.root)
        return ET.tostring(self.root, encoding="UTF-8", xml_declaration=True) + b"\n"


class Card(NamedTuple):
    standard_name: str
    name: str
    description: str
    series: dict
    elasticity: Optional[tuple]
    reference: Optional[Decimal]
    cte_definition: str


def elasticity_columns(young, poisson, warn):
    if not young:
        if poisson:
            warn("Коэффициент Пуассона без модуля Юнга не образует модель изотропной упругости.")
        return None

    if poisson and poisson[0][0] is None:
        poisson = [(temp, poisson[0][1]) for temp, _ in young]
    elif poisson and young[0][0] is None:
        young = [(temp, young[0][1]) for temp, _ in poisson]

    temperatures, young_values = map(list, zip(*young))
    columns = {YOUNG: young_values}
    if not poisson:
        warn("В изотропной упругости выгружен только модуль Юнга: дополните карточку коэффициентом Пуассона.")
    elif [temp for temp, _ in poisson] != temperatures:
        warn("Температуры E и ν не совпадают: выгружен только E, без интерполяции ν.")
    else:
        poisson_values = [value for _, value in poisson]
        columns[POISSON] = poisson_values
        columns[BULK] = [e / (3 * (1 - 2 * nu)) for e, nu in zip(young_values, poisson_values)]
        columns[SHEAR] = [e / (2 * (1 + nu)) for e, nu in zip(young_values, poisson_values)]
    return temperatures, columns


STRENGTH_KEYS = ("yield_strength", "tensile_strength")
PHYSICAL_KEYS = tuple(key for key in UNIT_FACTORS if key not in STRENGTH_KEYS)


def strength_key(name):
    return "".join(name.casefold().split())


def select_strength(material, requested, warn):
    candidates = []
    for group in material.get_strength_categories():
        properties = {key: material.get_category_prop_data(group, key) for key in STRENGTH_KEYS}
        if any(data and (data.get("temperature_value_pairs") or data.get("value") is not None)
               for data in properties.values()):
            candidates.append((material.category_name(group), properties))
    if requested is not None:
        choices = [item for item in candidates if strength_key(item[0]) == strength_key(requested)]
        if not choices:
            options = ", ".join(name or "без названия" for name, _ in candidates) or "нет"
            warn(f"Нет данных по категории «{requested}»; пределы не выгружены. Доступны: {options}.")
            return None, {}
        if len(choices) > 1:
            raise ValueError(f"несколько групп с категорией прочности «{requested}»")
        return choices[0]
    if len(candidates) > 1:
        options = ", ".join(name or "без названия" for name, _ in candidates)
        warn(f"Выбрана первая категория прочности «{candidates[0][0] or 'без названия'}». Доступны: {options}.")
    return candidates[0] if candidates else (None, {})


def load_card(path, settings, warn):
    raw = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    if not isinstance(raw, dict) or not isinstance(raw.get("metadata"), dict):
        raise ValueError("ожидался JSON материала с блоком metadata")
    meta = raw["metadata"]
    standard_name = meta.get("name_material_standard")
    alternatives = meta.get("name_material_alternative") or []
    if not isinstance(standard_name, str) or not standard_name.strip():
        raise ValueError("не заполнено metadata.name_material_standard")
    if not isinstance(alternatives, list) or not all(isinstance(alt, str) for alt in alternatives):
        raise ValueError("metadata.name_material_alternative должен быть списком строк")
    standard_name = standard_name.strip()
    alternatives = [alt.strip() for alt in alternatives if alt.strip()]
    name = f"{standard_name} ({', '.join(alternatives)})" if alternatives else standard_name

    material = Material(data=raw)
    category, strengths = select_strength(material, settings.strength_category, warn)
    properties = {key: material.get_physical_data(key) for key in PHYSICAL_KEYS}
    properties.update(strengths)
    series = {}
    for key, data in properties.items():
        try:
            series[key] = read_series(data, key, literal_cte=settings.cte_unit_1c == "literal")
        except (ValueError, DecimalException) as exc:
            raise ValueError(f"{key}: {exc}") from exc
        if key in ("density", "specific_heat", "coefficient_thermal_conductivity"):
            for temp, value in series[key]:
                if value <= 0:
                    location = f" при {format_number(temp)} °C" if temp is not None else ""
                    warn(f"{key}: исходное значение {format_number(value)}{location} сохранено; проверьте его.")

    young = series.pop("modulus_elasticity")
    poisson = series.pop("poisson_ratio")
    if young and not poisson and settings.poisson_ratio is not None:
        poisson = [(None, settings.poisson_ratio)]
        warn(f"Применён коэффициент Пуассона из настроек: {format_number(settings.poisson_ratio)}.")
    try:
        elasticity = elasticity_columns(young, poisson, warn)
    except DecimalException as exc:
        raise ValueError(f"modulus_elasticity: невозможно рассчитать упругие параметры: {exc}") from exc
    if not elasticity and not any(series.values()):
        warn("Нет свойств из списка экспорта: создана карточка без расчётных данных.")

    description = [str(meta.get("comment") or "").strip()]
    if category is not None:
        description.append(f"Категория прочности: {category or 'без названия'}.")
    return Card(standard_name, name, "\n".join(filter(None, description)), series, elasticity,
                settings.reference_temperature, settings.cte_definition)


def build_xml(cards):
    library = EngineeringData()
    for card in cards:
        library.add_material(card.name, card.description, card.series, card.elasticity, card.reference,
                             card.cte_definition)
    payload = library.to_bytes()
    ET.fromstring(payload)  # в частности, отлов недопустимых в XML символов в исходном тексте
    return payload


def find_jsons(directory):
    files = [path for path in directory.iterdir()
             if path.is_file() and path.suffix.lower() == ".json" and path.name.lower() != "source.json"]
    if not files:
        raise ValueError(f"JSON-файлы материалов не найдены в {directory}")
    return sorted(files, key=lambda path: (path.name.casefold(), path.name))


def file_name(standard_name):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", standard_name).strip(" .") or "material"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", stem.split(".")[0], re.IGNORECASE):
        stem = f"_{stem}"
    return f"{stem}.xml"


def write_xml(path, payload, overwrite):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite:
        with path.open("xb") as stream:
            stream.write(payload)
        return
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(payload)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def export(data_dir, output_dir, *, limit=None, separate=False, settings=ExportOptions()):
    try:
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("value должен быть положительным целым числом или None")
        if settings.poisson_ratio is not None and not -1 < settings.poisson_ratio < Decimal("0.5"):
            raise ValueError("poisson_ratio должен быть в (-1, 0.5)")
        if settings.reference_temperature is not None and settings.reference_temperature < Decimal("-273.15"):
            raise ValueError("reference_temperature не может быть ниже -273.15 °C")
        if settings.cte_definition not in ("secant", "instantaneous"):
            raise ValueError("cte_definition должен быть secant или instantaneous")
        if settings.cte_definition == "instantaneous" and settings.reference_temperature is not None:
            raise ValueError("reference_temperature используется только для секущего КТР")
        if settings.cte_unit_1c not in ("micro", "literal"):
            raise ValueError("cte_unit_1c должен быть micro или literal")

        cards = []
        names = set()
        for path in find_jsons(data_dir)[:limit]:
            def warn(message):
                print(f"Предупреждение [{path.name}]: {message}", file=sys.stderr)

            try:
                card = load_card(path, settings, warn)
                name_key = card.name.casefold()
                if name_key in names:
                    raise ValueError(f"повторяющееся имя материала: {card.name!r}")
                names.add(name_key)
                cards.append(card)
            except (OSError, ValueError, TypeError, DecimalException) as exc:
                raise ValueError(f"{path}: {exc}") from exc

        destination = output_dir / ("materials" if separate else "ansys_materials.xml")
        jobs = ([(destination / file_name(card.standard_name), [card]) for card in cards]
                if separate else [(destination, cards)])
        seen = set()
        for path, _ in jobs:
            key = path.name.casefold()
            if key in seen:
                raise ValueError(f"совпали имена выходных файлов: {path}")
            seen.add(key)
            if path.is_dir() or (not settings.overwrite and (path.exists() or path.is_symlink())):
                raise ValueError(f"выходной путь уже существует: {path}; измените OUTPUT_DIR или разрешите перезапись в options")

        if (settings.cte_definition == "secant" and
                any(card.series.get("coefficient_linear_expansion") for card in cards) and
                settings.reference_temperature is None):
            print("Предупреждение: КТР выгружен как секущий по образцу ANSYS; опорная температура не задана. "
                  "Проверьте тип КТР и опорную температуру перед расчётом.", file=sys.stderr)

        payloads = [(path, build_xml(batch)) for path, batch in jobs]
        for path, payload in payloads:
            write_xml(path, payload, settings.overwrite)
    except (OSError, ValueError, ET.ParseError, DecimalException) as exc:
        print(f"Ошибка экспорта: {exc}", file=sys.stderr)
        return 1
    print(f"Экспортировано материалов: {len(cards)}, XML-файлов: {len(jobs)}. Выход: {destination}")
    return 0


def main():
    return export(DATA_DIR, OUTPUT_DIR, limit=value, separate=separate_files, settings=options)


if __name__ == "__main__":
    raise SystemExit(main())
