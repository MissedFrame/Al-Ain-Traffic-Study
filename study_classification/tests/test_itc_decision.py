"""No GPU or footage required for the local ITC decision and review rules."""
import unittest
from study_classification.itc_decision import recognize, CODES
from study_classification.itc_metrics import summarize
from study_classification.itc_vision import DESCRIPTIONS


def case(body, count=0, age=200000, original="UNKNOWN"):
    native, coarse = {"CAR": ("Sedan","car"), "MC": ("Two-wheeler","motorcycle"),
                      "BUS": ("Bus","bus"), "VAN": ("Van","car")}.get(body,("Truck","truck"))
    row = dict(id="t1",itc_auto=original,camera="c",native_votes={native:3},label=coarse,
               crossings=1,crossed=True, views=[])
    outputs = []
    for i in range(3):
        v = dict(frame=i, elapsed_us=i*age,sha256=str(i),width_px=350,height_px=135,
                 overlap_fraction=.05,boundary=False)
        row["views"].append(v)
        hubs = [[.2+.6*j/(count-1),.80,.07,.16,.90] for j in range(count)] if count>1 else []
        outputs.append(dict(frame=i,sha256=str(i),scores={k:3 if k==body else 0 for k in DESCRIPTIONS},
                            wheels=hubs))
    return row, outputs


def vote(label):
    return [dict(frame=i,sha256=str(i),token_score=.92,mass=.98,choice=label) for i in range(3)]


def classify(body, n=0, **opts):
    row, items = case(body,n)
    row.update(opts.get("extra",{}))
    return recognize(row,items,opts.get("opinions",[]),opts.get("chassis",{}),
                     opts.get("flags",[]),opts.get("weight"))


class DecisionTests(unittest.TestCase):
    def test_seven_supported_classes_with_required_evidence(self):
        found = set()
        for body, count, weight, code in [("CAR",0,None,"CAR"), ("MC",0,None,"MC"), ("VAN",0,3500,"VAN"),
                                        ("BUS",0,None,"BUS"), ("RIGID",2,None,"RIGID2"),
                                        ("RIGID",3,None,"RIGID3"), ("ARTIC",5,None,"ARTIC3PLUS")]:
            result = classify(body,count,weight=weight)
            self.assertFalse(result["manual_review"])
            self.assertEqual(code, result["reviewed_output"])
            found.add(code)
        self.assertEqual(set(CODES),found)

    def test_van_weight_separated_from_body(self):
        result = classify("VAN",opinions=vote("VAN"))
        self.assertEqual(result["prediction"],"VAN")
        self.assertTrue(result["class_review"])
        self.assertEqual(result["reviewed_output"],"UNKNOWN")
        self.assertTrue(classify("VAN",weight=3501)["manual_review"])

    def test_ambiguous_or_inconsistent_axles(self):
        for body,count in (("ARTIC",2),("RIGID",4),("RIGID",0)):
            self.assertTrue(classify(body,count)["manual_review"])
        row, items = case("RIGID",3)
        items[0]["wheels"].pop(1)  # Keep both end hubs so this is a valid competing two-axle view.
        self.assertTrue(recognize(row,items,[],{},[])["manual_review"])

    def test_visual_axle_proposal_requires_verification(self):
        result = classify("ARTIC", chassis={"construction":vote("ARTIC"),"positions":vote("MORE")})
        self.assertEqual("ARTIC3PLUS",result["prediction"])
        self.assertTrue(result["manual_review"])
        for code, count in (("RIGID2","TWO"),("RIGID3","THREE")):
            result = classify("RIGID", opinions=vote(code),
                              chassis={"construction":vote("RIGID"),"positions":vote(count)})
            self.assertEqual(result["prediction"],code)
            self.assertTrue(result["manual_review"])

    def test_switches_repeats_and_contradictions_held(self):
        self.assertTrue(classify("CAR",flags=["position_jump"])["manual_review"])
        self.assertTrue(classify("MC",extra={"crossings":2})["manual_review"])
        row,items=case("CAR")
        items[1]["scores"].update(CAR=0, MC=4)
        self.assertTrue(recognize(row,items,[],{},[])["manual_review"])
        self.assertTrue(classify("BUS",opinions=vote("CAR"))["manual_review"])

    def test_no_bypassing_missing_independent_views(self):
        row, items = case("CAR",age=10000)
        self.assertTrue(recognize(row,items,[],{},[])["manual_review"])
        with self.assertRaises(ValueError):
            recognize(row,items,vote("CAR"),{},[])
        row, items = case("CAR")
        items[0]["sha256"]="other"
        with self.assertRaises(ValueError):
            recognize(row,items,[],{},[])

    def test_unscored_or_missing_references_and_review_union(self):
        rows = []
        for i in range(5):
            row, items=case("CAR" if i!=1 else "PICKUP")
            row.update(recognize(row,items,[],{},[]),id=str(i))
            rows.append(row)
        refs = {"0":dict(visual="CAR"),"1":dict(visual="CAR"),"2":dict(visual="CAR",notes="identity switch"),
                "3":dict(visual="BUS")}
        result = summarize(rows,[{"camera":"c","frames":5}],refs)
        by_code = {m["code"]:m for m in result["per_class"]}
        self.assertEqual(result["scoreable"],3)
        self.assertEqual(by_code["CAR"]["recall"],.5)
        self.assertEqual(by_code["CAR"]["precision"],.5)
        self.assertEqual(by_code["BUS"]["wrong"],1)
        self.assertIsNone(by_code["RIGID3"]["recall"])
        self.assertEqual(result["counts"]["manual"],3)
        self.assertEqual(result["counts"]["extra_audit"],2)
        self.assertEqual(rows[3]["prediction"],"CAR")

    def test_no_input_labels_produces_no_accuracy(self):
        row,items=case("VAN")
        row.update(recognize(row,items,[],{},[]))
        self.assertFalse(summarize([row],[{"camera":"c","frames":5}],{})["per_class"])
