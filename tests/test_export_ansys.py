import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET

from scripts import export_ansys as exporter


DOC = "Materials/MatML_Doc"
CARDS = f"{DOC}/Material/BulkDetails"
LOCALIZED = "Qualifier[@name='Localized Name']"


def prop(card, localized_name):
    return next((p for p in card.findall("PropertyData")
                 if p.findtext(LOCALIZED) == localized_name), None)


def values(prop_data, localized_name):
    return next(v.findtext("Data") for v in prop_data.findall("ParameterValue")
                if v.findtext(LOCALIZED) == localized_name)


def property_entry(key, **data):
    return {"property_name": key, "data": data}


class TestExportAnsys(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.input = self.directory / "material.json"
        self.output_dir = self.directory / "xml"
        self.output = self.output_dir / "ansys_materials.xml"

    def run_export(self, *, limit=None, separate=False, **settings):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            code = exporter.export(self.directory, self.output_dir, limit=limit,
                                   separate=separate, settings=exporter.ExportOptions(**settings))
        return code, errors.getvalue()

    def write_input(self, name="08Х16Н13М2Б", physical=(), strength=()):
        self.input.write_text(json.dumps({
            "metadata": {"name_material_standard": name, "name_material_alternative": ["ЭИ405", "ЭИ680 & A"]},
            "property_groups": [
                {"property_type": "physical", "properties": list(physical)},
                {"property_type": "mechanical", "strength_groups": list(strength)},
            ],
        }, ensure_ascii=False), encoding="utf-8")

    def test_tables_units_and_metadata(self):
        self.write_input(physical=[
            property_entry("density", value_unit="г/см³", value=7.85),
            property_entry("modulus_elasticity", value_unit="МПа", temperature_value_pairs=[[100, 190000], [20, 200000]]),
            property_entry("coefficient_linear_expansion", value_unit="1/С", temperature_value_pairs=[[100, 10.8]]),
            property_entry("coefficient_thermal_conductivity", value_unit="ккал/(ч*м*С)", value=10),
            property_entry("specific_heat", value_unit="кДж/(кг*К)", value=0.5),
        ])
        original = self.input.read_bytes()
        code, warning = self.run_export(poisson_ratio=Decimal(".25"), reference_temperature=Decimal(20))
        self.assertEqual(code, 0, warning)
        root = ET.parse(self.output)
        self.assertEqual(root.getroot().tag, "EngineeringData")
        self.assertEqual(root.getroot().get("version"), "21.2.0.240")
        card = root.find(CARDS)
        self.assertEqual(card.findtext("Name"), "08Х16Н13М2Б (ЭИ405, ЭИ680 & A)")
        self.assertEqual(prop(card, "Density").find("Data").get("format"), "string")
        self.assertEqual(values(prop(card, "Density"), "Density"), "7850")
        self.assertEqual(values(prop(card, "Density"), "Temperature"), "7.88860905221012e-31")
        elasticity = prop(card, "Isotropic Elasticity")
        self.assertEqual(values(elasticity, "Temperature"), "20,100")
        self.assertEqual(values(elasticity, "Young's Modulus"), "200000000000,190000000000")
        self.assertEqual(values(elasticity, "Poisson's Ratio"), "0.25,0.25")
        self.assertEqual(values(elasticity, "Shear Modulus"), "80000000000,76000000000")
        cte = prop(card, "Isotropic Secant Coefficient of Thermal Expansion")
        self.assertEqual(values(cte, "Temperature"), "100")
        self.assertEqual(values(cte, "Coefficient of Thermal Expansion"), "1.08e-5")
        self.assertEqual(values(prop(card, "Isotropic Thermal Conductivity"), "Thermal Conductivity"), "11.63")
        self.assertEqual(values(prop(card, "Specific Heat Constant Pressure"), "Specific Heat"), "500")
        ref = prop(card, "Isotropic Zero-Thermal-Strain Reference Temperature Secant")
        self.assertEqual(values(ref, "Zero-Thermal-Strain Reference Temperature"), "20")
        constant_card = exporter.EngineeringData()
        constant_card.add_material("Constant density", "", {"density": [(None, Decimal("7850"))]}, None, None, "secant")
        constant_prop = ET.fromstring(constant_card.to_bytes()).find(
            "Materials/MatML_Doc/Material/BulkDetails/PropertyData"
        )
        self.assertEqual(constant_prop.find("Data").get("format"), "string")
        self.assertEqual(values(constant_prop, "Density"), "7850")
        self.assertEqual(values(constant_prop, "Temperature"), "7.88860905221012e-31")
        metadata = root.find(f"{DOC}/Metadata")
        self.assertEqual({p.get("property") for p in card.findall("PropertyData")},
                         {d.get("id") for d in metadata.findall("PropertyDetails")})
        self.assertEqual({p.get("parameter") for p in card.findall(".//ParameterValue")},
                         {d.get("id") for d in metadata.findall("ParameterDetails")})
        young_meta = next(d for d in metadata.findall("ParameterDetails") if d.findtext("Name") == "Young's Modulus")
        self.assertEqual(young_meta.findtext("Units/Unit/Name"), "Pa")
        self.assertEqual(original, self.input.read_bytes())

    def test_strength_selection_does_not_mix_categories(self):
        self.write_input(strength=[
            {"strength_category": "КП26", "properties": [
                property_entry("yield_strength", value_unit="МПа", temperature_value_pairs=[[20, 260], [100, 250]]),
                property_entry("tensile_strength", property_unit="МПа", value=500),
            ]},
            {"strength_category": "КП30", "properties": [
                property_entry("yield_strength", property_unit="МПа", value=300),
            ]},
        ])
        code, warning = self.run_export()
        self.assertEqual(code, 0, warning)
        self.assertIn("КП26", warning)
        card = ET.parse(self.output).find(CARDS)
        strength = prop(card, "Tensile Yield Strength")
        self.assertEqual(values(strength, "Tensile Yield Strength"), "260000000,250000000")
        self.assertEqual(values(strength, "Temperature"), "20,100")
        code, warning = self.run_export(overwrite=True, strength_category="КП 30")
        self.assertEqual(code, 0, warning)
        card = ET.parse(self.output).find(CARDS)
        self.assertIn("КП30", card.findtext("Description"))
        self.assertEqual(prop(card, "Tensile Yield Strength").findtext("Data"), "300000000")
        self.assertIsNone(prop(card, "Tensile Ultimate Strength"))

    def test_separate_files_and_no_overwrite(self):
        self.write_input(name="ЭИ405/ЭИ680")
        other = self.directory / "other.json"
        other.write_text('{"metadata":{"name_material_standard":"Сталь 20"}}', encoding="utf-8")
        out = self.output_dir / "materials"
        code, warning = self.run_export(separate=True)
        self.assertEqual(code, 0, warning)
        self.assertIn("без расчётных данных", warning)
        files = list(out.glob("*.xml"))
        self.assertEqual({p.name for p in files}, {"ЭИ405_ЭИ680.xml", "Сталь 20.xml"})
        self.assertTrue(all(len(ET.parse(path).findall(CARDS)) == 1 for path in files))
        code, warning = self.run_export(separate=True)
        self.assertEqual(code, 1)
        self.assertIn("уже существует", warning)

    def test_invalid_units_and_missing_poisson(self):
        self.write_input(physical=[property_entry("modulus_elasticity", value_unit="bad", value=200)])
        code, warning = self.run_export()
        self.assertEqual(code, 1)
        self.assertIn("неизвестная", warning)
        self.assertFalse(self.output.exists())
        self.write_input(physical=[property_entry("modulus_elasticity", value_unit="ГПа", value=200)])
        code, warning = self.run_export()
        self.assertEqual(code, 0, warning)
        self.assertIn("только модуль Юнга", warning)
        elasticity = prop(ET.parse(self.output).find(CARDS), "Isotropic Elasticity")
        self.assertEqual(values(elasticity, "Young's Modulus"), "200000000000")
        self.assertFalse(any(v.findtext(LOCALIZED) == "Poisson's Ratio" for v in elasticity.findall("ParameterValue")))

    def test_literal_cte_and_duplicate_temperature(self):
        data = {"value_unit": "1/°C", "temperature_value_pairs": [[100, "0,0000108"]]}
        self.assertEqual(exporter.read_series({"value_unit": "1/°C", "temperature_value_pairs": [[100, 10.8]]},
                                              "coefficient_linear_expansion"),
                         [(Decimal(100), Decimal("0.0000108"))])
        self.assertEqual(exporter.read_series(data, "coefficient_linear_expansion", literal_cte=True),
                         [(Decimal(100), Decimal("0.0000108"))])
        with self.assertRaisesRegex(ValueError, "при одной температуре"):
            exporter.read_series({"value_unit": "кг/м3", "temperature_value_pairs": [[20, 7850], [20, 7800]]}, "density")

    def test_instantaneous_cte_definition(self):
        self.write_input(physical=[
            property_entry("coefficient_linear_expansion", value_unit="10^-6/C",
                           temperature_value_pairs=[[100, 10.8]])
        ])
        code, warning = self.run_export(cte_definition="instantaneous")
        self.assertEqual(code, 0, warning)
        card = ET.parse(self.output).find(CARDS)
        expansion = prop(card, "Isotropic Instantaneous Coefficient of Thermal Expansion")
        self.assertEqual(expansion.findtext("Qualifier[@name='Definition']"), "Instantaneous")
        self.assertEqual(values(expansion, "Coefficient of Thermal Expansion"), "1.08e-5")
        self.assertIsNone(prop(card, "Isotropic Zero-Thermal-Strain Reference Temperature Secant"))
        self.assertNotIn("опорная температура не задана", warning)

    def test_main_uses_value_and_ignores_source_json(self):
        self.input = self.directory / "t.json"
        self.write_input(name="Первая")
        (self.directory / "z.json").write_text("invalid", encoding="utf-8")
        (self.directory / "source.json").write_text("not a material", encoding="utf-8")
        with patch.multiple(exporter, DATA_DIR=self.directory, OUTPUT_DIR=self.output_dir,
                            value=1, separate_files=False), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(exporter.main(), 0)
        cards = ET.parse(self.output).findall(CARDS)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0].findtext("Name").startswith("Первая"))


if __name__ == "__main__":
    unittest.main()
