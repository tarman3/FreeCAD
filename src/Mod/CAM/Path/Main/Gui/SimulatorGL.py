# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2017 Shai Seger <shaise at gmail>
# SPDX-FileNotice: Part of the FreeCAD project.

################################################################################
#                                                                              #
#   FreeCAD is free software: you can redistribute it and/or modify            #
#   it under the terms of the GNU Lesser General Public License as             #
#   published by the Free Software Foundation, either version 2.1              #
#   of the License, or (at your option) any later version.                     #
#                                                                              #
#   FreeCAD is distributed in the hope that it will be useful,                 #
#   but WITHOUT ANY WARRANTY; without even the implied warranty                #
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.                    #
#   See the GNU Lesser General Public License for more details.                #
#                                                                              #
#   You should have received a copy of the GNU Lesser General Public           #
#   License along with FreeCAD. If not, see https://www.gnu.org/licenses       #
#                                                                              #
################################################################################

"""
Command and task window handler for the OpenGL based CAM simulator
"""

import math
import os
import FreeCAD
import Part
import Path
import Path.Base.Util as PathUtil
import Path.Dressup.Utils as PathDressup
from Machine.models.machine import AxisRole, RotationStrategy
from Path.Base.Generator import rotation
from Path.Post import Utils as PostUtils
import Path.Main.Workplane as PathWorkplane
from PathScripts import PathUtils
import CAMSimulator

from FreeCAD import Vector, Placement, Rotation

translate = FreeCAD.Qt.translate

if FreeCAD.GuiUp:
    import FreeCADGui
    from PySide import QtGui, QtCore
    from PySide.QtGui import QDialogButtonBox

_filePath = os.path.dirname(os.path.abspath(__file__))

# The detail slider's positions, left to right: the rays' spacing near the model in mm, -1 for
# none, 0 for automatic. CAMSimulator never goes much finer than 4 mm / Accuracy (DetailSpacing).
DETAIL_STEPS = (-1.0, 0.8, 0.6, 0.4, 0.0)
SIM_PREFS = "User parameter:BaseApp/Preferences/Mod/CAM/Simulator"


# CAMSimulator's ray planner (DexelSimulation.cpp): the Accuracy range, the rays per longest stock
# side and per tool diameter at quality 10, the spacing in mm at quality 1 without tools, near the
# model, and for a stock with shapes of its own, how many times rays halve at most, and the slack
# before they do
QUALITY_RANGE = (1, 10)
RAYS_PER_SIDE = 60.0
RAYS_PER_DIAMETER = 4.0
MIN_SPACING = 4.0
DETAIL_SPACING = 16.0
MAX_LEVEL = 3
LEVEL_SLACK = 1.25
# how often the panel asks the simulator for the spacings it set up, ms, and for how many times
PLAN_POLL_MS = 250
PLAN_POLLS = 240


def _clampQuality(quality):
    return min(max(quality, QUALITY_RANGE[0]), QUALITY_RANGE[1])


def StockSpacing(maxDimension, quality, diameters=(), detailed=False):
    """Return the stock's ray spacing, mm, as CAMSimulator plans it for quality 1 to 10: the
    longest side over 60 times quality, at least what the smallest of the tools' diameters needs
    (4 rays across at quality 10), or 4 mm over quality without tools. detailed: the stock has
    shapes of its own (HasShapesOfItsOwn), so no coarser than without tools. A toothed tool such
    as a thread mill can make it closer still; that is left out here."""
    q = _clampQuality(quality)
    if diameters:
        tools = min(diameters) / RAYS_PER_DIAMETER * QUALITY_RANGE[1] / q
    else:
        tools = MIN_SPACING / q
    if detailed:
        tools = min(tools, DETAIL_SPACING / q)
    return max(maxDimension / (RAYS_PER_SIDE * q), tools)


# a stock with more faces than a box, or with a face that is not flat, has shapes of its own, as
# CAMSimulator counts them
PLAIN_STOCK_FACES = 6


def HasShapesOfItsOwn(shape):
    """Whether shape, a stock, is no plain block: cut by an earlier Job, say, or a round blank."""
    faces = shape.Faces
    return len(faces) > PLAIN_STOCK_FACES or not all(map(PathUtil.isPlanarFace, faces))


def SnapToDetail(spacing, quality, detail):
    """Return the stock's ray spacing, mm, as CAMSimulator moves it from StockSpacing for a
    DETAIL_STEPS value: the value (4 mm over quality for automatic) rounded to a tenth of a mm,
    times 8, 4, 2 or 1, the first at most 1.25 times spacing, when that is at least spacing / 2.5;
    otherwise spacing unchanged. Its halvings then meet the value exactly."""
    if detail < 0:
        return spacing
    q = _clampQuality(quality)
    # to a tenth, half away from zero as C++ rounds
    target = math.floor(max(detail, MIN_SPACING / q) * 10 + 0.5) / 10
    for level in range(MAX_LEVEL, -1, -1):
        snapped = target * 2**level
        if snapped <= LEVEL_SLACK * spacing:
            return snapped if snapped >= spacing / (2 * LEVEL_SLACK) else spacing
    return spacing


def DetailSpacing(spacing, quality, detail):
    """Return the rays' spacing near the model, mm, as CAMSimulator picks it from the stock's
    spacing and a DETAIL_STEPS value: the stock's spacing halved up to three times, nearest the
    value, never finer than 4 mm over quality by more than 1.25 times; the stock's spacing for
    none."""
    if detail < 0:
        return spacing
    floor = MIN_SPACING / _clampQuality(quality)
    target = max(detail, floor)
    level = 0
    while level < MAX_LEVEL and spacing / 2**level > math.sqrt(2) * target:
        level += 1
    while level > 0 and spacing / 2**level < floor / LEVEL_SLACK:
        level -= 1
    return spacing / 2**level


# Operations that clear material for a later one to finish, and the properties by which an
# operation leaves stock on the model: an operation of either kind is roughing, and CAMSimulator
# gives its cuts near the model no closer rays. A pocket that leaves no stock is the finish, and so
# is a clearing operation that ends with a finish pass (Adaptive's FinishingProfile).
ROUGHING_OPS = ("Path.Op.Adaptive", "Path.Op.MillFace", "Path.Op.MillFacing")
POCKET_OPS = ("Path.Op.Pocket", "Path.Op.PocketShape")
STOCK_LEFT = (
    "StockToLeave",
    "ZStockToLeave",
    "AxialStockToLeave",
    "RadialStockToLeave",
    "RadialStockToLeaveInner",
    "RadialStockToLeaveOuter",
    "OffsetExtra",
    "DepthOffset",
)


def IsRoughing(op):
    """Return True when op (or the operation under its dressups) is a clearing operation without
    a finish pass or leaves stock on the model for a later one."""
    base = PathDressup.baseOp(op)
    module = type(getattr(base, "Proxy", None)).__module__
    if module in ROUGHING_OPS and not getattr(base, "FinishingProfile", False):
        return True
    # a pocket's ExtraOffset leaves stock on its walls when above 0
    names = STOCK_LEFT + ("ExtraOffset",) if module in POCKET_OPS else STOCK_LEFT
    for name in names:
        value = getattr(base, name, None)
        if value is not None and float(getattr(value, "Value", value)) > 0:
            return True
    return False


# A round tip's width across, mm, by ToolBit shape: ball, bull nose corner, roundover radius.
ROUND_TIPS = {
    "Ballend": lambda tool: _length(tool, "Diameter"),
    "Lollipop": lambda tool: _length(tool, "Diameter"),
    "TaperedBallNose": lambda tool: _length(tool, "Diameter"),
    "Bullnose": lambda tool: 2 * _length(tool, "CornerRadius"),
    "Radius": lambda tool: 2 * _length(tool, "CuttingRadius"),
}
# rays across a round tip, and across a 3D finish's stepover, for its scallops to show
RAYS_ACROSS_TIP = 10
RAYS_ACROSS_STEPOVER = 2
# rays along the radius of the smallest arc a finish cuts
RAYS_ALONG_ARC = 4


def _length(obj, name):
    """Return the property name of obj in mm, 0 without it."""
    value = getattr(obj, name, None)
    return float(getattr(value, "Value", value)) if value is not None else 0.0


def RecommendedDetail(ops):
    """Return the rays' spacing near the model, mm, the finishing operations among ops ask for,
    or None when none asks: the closest of about RAYS_ACROSS_TIP rays across a round tip, half a
    3D finish's stepover, and a quarter of the radius of the smallest arc it cuts, the operation's
    own and not a dressup's (lead-in and lead-out arcs are in the air). A flat end mill along
    straight walls asks for none. CAMSimulator keeps it no finer than 4 mm / quality."""
    wanted = []
    for op in ops:
        if IsRoughing(op):
            continue
        tool = getattr(PathDressup.toolController(op), "Tool", None)
        if tool is None:
            continue
        base = PathDressup.baseOp(op)
        width = ROUND_TIPS.get(getattr(tool, "ShapeType", ""), lambda _tool: 0.0)(tool)
        if width > 0:
            wanted.append(width / RAYS_ACROSS_TIP)
            if hasattr(base, "StepOver"):
                # a quantity is a length; a plain number is a percent of the tool's diameter
                stepover = base.StepOver
                if hasattr(stepover, "Value"):
                    stepover = float(stepover.Value)
                else:
                    stepover *= _length(tool, "Diameter") / 100.0
                if stepover > 0:
                    wanted.append(stepover / RAYS_ACROSS_STEPOVER)
        radii = []
        for command in getattr(getattr(base, "Path", None), "Commands", []):
            if command.Name in ("G2", "G3", "G02", "G03"):
                p = command.Parameters
                radius = p.get("R") or math.sqrt(sum(p.get(k, 0.0) ** 2 for k in "IJK"))
                if radius > 1e-3:
                    radii.append(radius)
        if radii:
            wanted.append(min(radii) / RAYS_ALONG_ARC)
    return min(wanted) if wanted else None


def RecommendedAccuracy(recommended):
    """Return the Accuracy values recommended for a RecommendedDetail value: 8 or more, and high
    enough that 4 mm over it reaches the value."""
    if recommended is None:
        return range(8, 11)
    return range(min(max(math.ceil(MIN_SPACING / (LEVEL_SLACK * recommended) - 1e-6), 8), 10), 11)


def IsSame(x, y):
    """Check if two floats are the same within an epsilon"""
    return abs(x - y) < 0.0001


def RadiusAt(edge, p):
    """Find the tool radius within a point on its circumference"""
    x = edge.valueAt(p).x
    y = edge.valueAt(p).y
    return math.sqrt(x * x + y * y)


class CAMSimTaskUi:
    """Handles the simulator task panel"""

    def __init__(self, parent):
        # this will create a Qt widget from our ui file
        self.form = FreeCADGui.PySideUic.loadUi(":/panels/TaskCAMSimulator.ui")
        self.parent = parent

    def getStandardButtons(self, *_args):
        """Task panel needs only Close button"""
        return QDialogButtonBox.Close

    def reject(self):
        """User Pressed the Close button"""
        self.parent.cancel()
        FreeCADGui.Control.closeDialog()


def TablePose(machine, placement, current=None):
    """TablePose(machine, placement, current=None) ... Return (rotation, positions): how the
    machine's rotary table turns the part to cut on placement's work plane, and the rotary axis
    positions that give it, solved the way the post solves them. current holds the previous
    operation's positions, which the solver stays nearest to.

    The simulator turns the part by the rotation, so on a trunnion the tool stays vertical and
    the part tilts under it; a tilting head leaves the part alone. Without a machine that
    reaches the plane, the part is turned the shortest way that makes the tool axis vertical and
    positions is None."""
    z = Vector(0, 0, 1)
    axis = placement.Rotation.multVec(z)
    rotary = machine is not None and machine.has_rotary_axes
    chain = rotation.build_kinematic_chain(machine) if rotary else []
    if axis.isEqual(z, 1e-6):
        return Rotation(), {ax.name: 0.0 for ax in chain} if rotary else None
    if rotary:
        result = rotation.solve_orientation(machine, axis, current_state=current)
        if result.success:
            table = [ax for ax in chain if ax.role == AxisRole.TABLE_ROTARY]
            return rotation.compute_rotation_matrix(table, result.angles), result.angles
    return Rotation(axis, z), None


def ProgramFrame(job, machine, placement, positions):
    """Return placement, a work plane frame in the document, as the post writes paths in it
    (Processor._expand_workplane_frames): measured from the Job's zero and, on a rotary machine,
    turned by the rotary positions, but for a tilted plane the post declares (TWP), whose paths
    it writes as they are."""
    program = PathWorkplane.toProgram(job, placement)
    if machine is None or not machine.has_rotary_axes:
        return program
    z = Vector(0, 0, 1)
    tilted = not program.Rotation.multVec(z).isEqual(z, 1e-6)
    if tilted and machine.kinematics.rotation_strategy == RotationStrategy.TWP:
        return Placement()
    chain = rotation.build_kinematic_chain(machine)
    turn = rotation.compute_rotation_matrix(chain, positions) if positions else Rotation()
    return Placement(Vector(), turn).multiply(program)


def RotaryAxes(machine):
    """Return the machine's (table, head) rotary axes, in the order compute_rotation_matrix
    applies them: each one's axes from the one nearest the part or tool out to the one on the
    machine, as they are mounted on each other; mounted on neither, a table's azimuth (about Z)
    first and a head's tilt first."""
    if machine is None or not machine.has_rotary_axes:
        return [], []

    def applied(axes, table):
        if all(axes[i].parent == axes[i - 1].name for i in range(1, len(axes))):
            return axes[::-1]
        return sorted(axes, key=lambda ax: (abs(ax.rotation_vector.z) > 0.9) != table)

    chain = rotation.build_kinematic_chain(machine)
    table = [ax for ax in chain if ax.role == AxisRole.TABLE_ROTARY]
    head = [ax for ax in chain if ax.role == AxisRole.HEAD_ROTARY]
    return applied(table, True), applied(head, False)


def LastRotaryPositions(op, axes):
    """LastRotaryPositions(op, axes) ... Return {axis name: position} for each axis op's path
    moves, as the path leaves it. Used for operations that turn the rotaries themselves, such
    as a 4th-axis surface."""
    positions = {}
    commands = op.Path.Commands if op.Path else []
    for ax in axes:
        for cmd in reversed(commands):
            if ax.name in cmd.Parameters:
                positions[ax.name] = float(cmd.Parameters[ax.name])
                break
    return positions


def PostUnits(job, machine):
    """The units the Job's program is posted in, "metric" or "imperial": the machine's output
    units, else the post's own: a legacy post writes inches when its arguments say --inches. ""
    for a Job with neither."""
    if machine is not None:
        from Machine.models.machine import OutputUnits

        return "imperial" if machine.output.units == OutputUnits.IMPERIAL else "metric"
    if not getattr(job, "PostProcessor", ""):
        return ""
    return "imperial" if "--inches" in (getattr(job, "PostProcessorArgs", "") or "") else "metric"


def TSError(msg):
    """Display error message"""
    QtGui.QMessageBox.information(None, "Path Simulation", msg)


class CAMSimulation:
    """Handles and prepares CAM jobs for simulation"""

    def __init__(self):
        self.quality = 10
        self.detail = 0.0
        self.simDetail = 0.0  # what the simulator is given: Auto made a spacing or none
        self.jobs = []
        self.taskForm = None
        self.millSim = None
        self.job = None
        self.activeOps = []
        self.stock = None
        self.operations = []
        self.baseShape = None

    def Connect(self, but, sig):
        """Connect task panel buttons"""
        QtCore.QObject.connect(but, QtCore.SIGNAL("clicked()"), sig)

    def FindClosestEdge(self, edges, px, pz):
        """Convert tool shape to tool profile needed by GL simulator"""
        for edge in edges:
            p1 = edge.FirstParameter
            p2 = edge.LastParameter
            rad1 = RadiusAt(edge, p1)
            z1 = edge.valueAt(p1).z
            if IsSame(px, rad1) and IsSame(pz, z1):
                return edge, p1, p2
            rad2 = RadiusAt(edge, p2)
            z2 = edge.valueAt(p2).z
            if IsSame(px, rad2) and IsSame(pz, z2):
                return edge, p2, p1
            # sometimes a flat circle is without edge, so return edge with
            # same height and later a connecting edge will be interpolated
            if IsSame(pz, z1):
                return edge, p1, p2
            if IsSame(pz, z2):
                return edge, p2, p1
        return None, 0.0, 0.0

    def FindTopMostEdge(self, edges):
        """Examine tool solid edges and find the top most one"""
        maxz = -99999999.0
        topedge = None
        top_p1 = 0.0
        top_p2 = 0.0
        for edge in edges:
            p1 = edge.FirstParameter
            p2 = edge.LastParameter
            z = edge.valueAt(p1).z
            if z > maxz:
                topedge = edge
                top_p1 = p1
                top_p2 = p2
                maxz = z
            z = edge.valueAt(p2).z
            if z > maxz:
                topedge = edge
                top_p1 = p2
                top_p2 = p1
                maxz = z
        return topedge, top_p1, top_p2

    def GetToolProfile(self, tool, resolution):
        """Get the edge profile of a tool solid. Basically locating the
        side edge that OCC creates on any revolved object
        """
        shape = tool.Shape.copy()
        shape.Placement = Placement()
        sideEdgeList = []
        for _i, edge in enumerate(shape.Edges):
            if not edge.isClosed():
                # v1 = edge.firstVertex()
                # v2 = edge.lastVertex()
                # tp = "arc" if type(edge.Curve) is Part.Circle else "line"
                sideEdgeList.append(edge)

        # sort edges as a single 3d line on the x-z plane

        # first find the topmost edge
        edge, p1, p2 = self.FindTopMostEdge(sideEdgeList)
        profile = [RadiusAt(edge, p1), edge.valueAt(p1).z]
        endrad = 0.0
        # one by one find all connecting edges
        while edge is not None:
            sideEdgeList.remove(edge)
            if isinstance(edge.Curve, Part.Circle):
                # if edge is curved, approximate it with lines based on resolution
                nsegments = int(edge.Length / resolution) + 1
                step = (p2 - p1) / nsegments
                location = p1 + step
                while nsegments > 0:
                    endrad = RadiusAt(edge, location)
                    endz = edge.valueAt(location).z
                    profile.append(endrad)
                    profile.append(endz)
                    location += step
                    nsegments -= 1
            else:
                endrad = RadiusAt(edge, p2)
                endz = edge.valueAt(p2).z
                profile.append(endrad)
                profile.append(endz)
            edge, p1, p2 = self.FindClosestEdge(sideEdgeList, endrad, endz)
            if edge is None:
                break
            startrad = RadiusAt(edge, p1)
            if not IsSame(startrad, endrad):
                profile.append(startrad)
                startz = edge.valueAt(p1).z
                profile.append(startz)

        return profile

    def Activate(self):
        """Invoke the simulator task panel"""
        self.taskForm = CAMSimTaskUi(self)
        form = self.taskForm.form
        self.Connect(form.toolButtonPlay, self.SimPlay)
        form.sliderAccuracy.valueChanged.connect(self.onAccuracyBarChange)
        form.sliderDetail.setValue(
            FreeCAD.ParamGet(SIM_PREFS).GetInt("DetailNearModel", len(DETAIL_STEPS) - 1)
        )
        form.sliderDetail.valueChanged.connect(self.onAccuracyBarChange)
        # the recommended values, green under each slider
        form.sliderAccuracy.band = _SliderBand(form.sliderAccuracy)
        form.sliderDetail.band = _SliderBand(form.sliderDetail)
        # Near model is always Auto, which gives RecommendedDetail's value, or none when the
        # finishing operations ask for nothing
        form.sliderDetail.band.mark({len(DETAIL_STEPS) - 1})
        self.planned = None
        self.planKey = None
        self.planTimer = QtCore.QTimer()
        self.planTimer.setInterval(PLAN_POLL_MS)
        self.planTimer.timeout.connect(self._pollPlanned)
        # The simulator saves its Dexel switch as it is flipped; Near model is for dexels only.
        # The group is kept: its observers go when it does.
        self.simPrefs = FreeCAD.ParamGet(SIM_PREFS)
        self.prefsObserver = _PrefObserver("Dexel", self.onAccuracyBarChange)
        # however the panel goes (Close, another task panel, the document closing), nothing is
        # left to call it once its widgets are gone
        form.destroyed.connect(self.cancel)
        self.onAccuracyBarChange()

        prefs = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/CAM")
        if prefs.GetBool("SimulatorFollowsVisibility"):
            form.followsVisibility.setCheckState(QtCore.Qt.CheckState.Checked)
        form.followsVisibility.clicked.connect(self.followsVisibilityChange)

        self._populateJobSelection(form)
        form.comboJobs.currentIndexChanged.connect(self.onJobChange)
        self.onJobChange()
        form.listOperations.itemChanged.connect(self.onOperationItemChange)
        FreeCADGui.Control.showDialog(self.taskForm)
        # attached once the panel shows, so a refused panel leaves nothing behind
        self.simPrefs.Attach(self.prefsObserver)
        self.millSim = CAMSimulator.PathSim()
        self.job = self.jobs[self.taskForm.form.comboJobs.currentIndex()]
        # self.SetupSimulation()

    def _populateJobSelection(self, form):
        """Make Job selection combobox"""
        # Get list of Job objects in active document
        jobList = FreeCAD.ActiveDocument.findObjects("Path::FeaturePython", "Job.*")

        # Get name of selected Job
        jobName = ""
        selection = FreeCADGui.Selection.getSelection()
        if selection:  #  Identify job selected by user
            job = PathUtils.findParentJob(selection[0])
            if job:
                jobName = job.Name

        # Prepare combobox
        form.comboJobs.blockSignals(True)
        form.comboJobs.clear()
        form.comboJobs.blockSignals(False)

        # Get index of selected Job
        setJobIdx = 0
        for i, job in enumerate(jobList):
            # Populate the job selection combobox
            form.comboJobs.addItem(job.ViewObject.Icon, job.Label)
            self.jobs.append(job)
            if job.Name == jobName:
                setJobIdx = i

        # Preselect GUI-selected job in the combobox
        form.comboJobs.setCurrentIndex(setJobIdx)

    def SetupSimulation(self):
        """Prepare all selected job operations for simulation"""
        form = self.taskForm.form
        self.activeOps = []
        for i in range(form.listOperations.count()):
            if form.listOperations.item(i).checkState() == QtCore.Qt.CheckState.Checked:
                self.activeOps.append(self.operations[i])

        self.stock = self.job.Stock.Shape

    def onJobChange(self):
        """When a new job is selected from the drop-down, update job operation list"""
        prefs = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/CAM")
        followsVisibility = prefs.GetBool("SimulatorFollowsVisibility")
        form = self.taskForm.form
        j = self.jobs[form.comboJobs.currentIndex()]
        self.job = j
        form.listOperations.clear()
        self.operations = []
        allhidden = all(
            not op.Visibility
            for op in PathUtils.getOperations(j, unpackArrays=True)
            if PathUtil.opProperty(op, "Active")
        )
        for op in PathUtils.getOperations(j, unpackArrays=True):
            if PathUtil.opProperty(op, "Active"):
                listItem = QtGui.QListWidgetItem(op.ViewObject.Icon, op.Label)
                listItem.setFlags(listItem.flags() | QtCore.Qt.ItemIsUserCheckable)
                if followsVisibility and not op.Visibility and not allhidden:
                    listItem.setCheckState(QtCore.Qt.CheckState.Unchecked)
                else:
                    listItem.setCheckState(QtCore.Qt.CheckState.Checked)
                self.operations.append(op)
                form.listOperations.addItem(listItem)
        if len(j.Model.OutList) > 0:
            self.baseShape = Part.makeCompound([o.Shape for o in j.Model.OutList])
        else:
            self.baseShape = None
        self.onAccuracyBarChange()

    def onAccuracyBarChange(self):
        """Update simulation quality and the detail near the model, each label showing the ray
        spacing it gives this Job's stock; with the dexel stock off (CSG), no spacing and no
        detail near the model"""
        form = self.taskForm.form
        dexel = FreeCAD.ParamGet(SIM_PREFS).GetBool("Dexel", True)
        for widget in (form.labelDetailName, form.sliderDetail, form.labelDetail):
            widget.setEnabled(dexel)
        checked = [
            op
            for i, op in enumerate(getattr(self, "operations", []))
            if form.listOperations.item(i).checkState() == QtCore.Qt.CheckState.Checked
        ]
        # the finishing operations' spacing near the model, read once per set of operations
        key = tuple(op.Name for op in checked)
        if getattr(self, "recommendedFor", None) != key:
            self.recommendedFor = key
            self.recommended = RecommendedDetail(checked)
        self.quality = form.sliderAccuracy.value()
        position = form.sliderDetail.value()
        self.detail = DETAIL_STEPS[position]
        FreeCAD.ParamGet(SIM_PREFS).SetInt("DetailNearModel", position)
        # Auto gives the simulator the finishing operations' spacing, or none when they ask none
        if self.detail == 0:
            self.simDetail = self.recommended if self.recommended is not None else -1.0
        else:
            self.simDetail = self.detail
        qualText = translate("CAM_Simulator", "High")
        if self.quality < 4:
            qualText = translate("CAM_Simulator", "Low")
        elif self.quality < 9:
            qualText = translate("CAM_Simulator", "Medium")
        detailText = (
            translate("CAM_Simulator", "Off")
            if self.detail < 0
            else (translate("CAM_Simulator", "Auto") if self.detail == 0 else "")
        )
        rays = self._stockRays(checked, self.quality)
        if rays is not None:
            spacing = SnapToDetail(rays, self.quality, self.simDetail)
            near = DetailSpacing(spacing, self.quality, self.simDetail)
            # once simulated with these settings, what the simulator set up: it may have made
            # one grid as close as the model's detail, or coarsened that to fit in memory
            coarsened = 0
            if self.planned is not None and self.planKey == self._planKey():
                spacing, near, coarsened = self.planned

            def length(mm):
                # the ray spacing in mm to a tenth, no unit, to compare settings by; a
                # hundredth below that (a thread mill's)
                return "%.1f" % mm if mm >= 0.095 else "%.2f" % mm

            qualText = "%s, %s" % (qualText, length(spacing))
            if self.simDetail >= 0:
                detailText = "%s, %s" % (detailText, length(near)) if detailText else length(near)
                if coarsened:
                    detailText += translate("CAM_Simulator", " (coarser: memory)")
            elif self.detail == 0:
                detailText += translate("CAM_Simulator", ", none needed")
        form.labelAccuracy.setText(qualText)
        form.labelDetail.setText(detailText)
        form.sliderAccuracy.band.mark(RecommendedAccuracy(self.recommended))

    def _stockRays(self, checked, quality):
        """Return the stock's ray spacing, mm, for the checked operations at quality; None with
        the dexel stock off (CSG) or no stock."""
        stock = getattr(getattr(getattr(self, "job", None), "Stock", None), "Shape", None)
        if not FreeCAD.ParamGet(SIM_PREFS).GetBool("Dexel", True):
            return None
        if stock is None or stock.isNull():
            return None
        bb = stock.BoundBox
        # the tools of the checked operations, as the simulation will use them
        tools = [getattr(PathDressup.toolController(op), "Tool", None) for op in checked]
        diameters = [float(tool.Diameter) for tool in tools if tool is not None]
        return StockSpacing(
            max(bb.XLength, bb.YLength, bb.ZLength), quality, diameters, HasShapesOfItsOwn(stock)
        )

    def followsVisibilityChange(self):
        """Update job list in accordance with operations visibility"""
        form = self.taskForm.form
        state = form.followsVisibility.isChecked()
        prefs = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/CAM")
        prefs.SetBool("SimulatorFollowsVisibility", state)
        self.onJobChange()

    def onOperationItemChange(self, _item):
        """Check if at least one operation is selected to enable the Play button"""
        playvalid = False
        form = self.taskForm.form
        for i in range(form.listOperations.count()):
            if form.listOperations.item(i).checkState() == QtCore.Qt.CheckState.Checked:
                playvalid = True
                break
        form.toolButtonPlay.setEnabled(playvalid)
        # the tools used set the ray spacing the labels show
        self.onAccuracyBarChange()

    def SimPlay(self):
        """Activate the simulation"""
        self.SetupSimulation()
        self.millSim.ResetSimulation(FreeCADGui.getDocument(self.job.Document))
        machine = self.job.Proxy.getMachine()
        # each axis turns at its own rate and in the machine's sequence: the table's turn the
        # part, the head's tilt the tool
        table, head = RotaryAxes(machine)
        axes = table + head
        # degrees per second the rotaries turn to a new pose; the slowest axis sets the pace
        indexRate = min((ax.max_velocity for ax in axes), default=0.0) / 60.0
        self.millSim.SetRotaryAxes(
            [
                (ax.name, ax.rotation_vector, ax.max_velocity / 60.0, ax.sequence, ax in head)
                for ax in axes
            ]
        )
        # lengths and feeds shown as the post writes them
        self.postUnits = PostUnits(self.job, machine)
        self.millSim.SetUnits(self.postUnits)
        # the work coordinates are drawn at the Job's zero
        self.millSim.SetWorkZero(PathWorkplane.zeroPlacement(self.job))
        positions = None
        # each operation's tool, for the tool the program's next change takes
        jobTools = [PathDressup.toolController(op).ToolNumber for op in self.activeOps]
        for index, op in enumerate(self.activeOps):
            tc = PathDressup.toolController(op)
            tool = tc.Tool
            toolNumber = tc.ToolNumber
            # arcs in the profile become chords: finer at high quality, where the cut surface
            # is fine enough to show them
            toolProfile = self.GetToolProfile(tool, 0.25 if self.quality >= 9 else 0.5)
            # the tool the program's next change takes, 0 for none
            nextTool = next((t for t in jobTools[index + 1 :] if t != toolNumber), 0)
            self.millSim.BeginOperation(op.Label, nextTool, IsRoughing(op))
            self.millSim.AddTool(toolProfile, toolNumber, tool.Diameter, 1, name=tool.Label)
            # The simulation runs at the programmed feeds. As in the cycle time estimate, a G0
            # without F moves at the tool controller's rapid rate (its feed if none is set) and a
            # feed move without F at its horizontal feed; a G0 or G1 with only F sets them.
            # Not listed: the post writes none of these. The spindle is shown with the feed.
            hFeed = tc.HorizFeed.Value
            rapid = tc.HorizRapid.Value or hFeed
            if rapid > 0:
                self.millSim.AddCommand(Path.Command("G0", {"F": rapid}), False)
            if hFeed > 0:
                self.millSim.AddCommand(Path.Command("G1", {"F": hFeed}), False)
            if tc.SpindleDir == "None" or tc.SpindleSpeed <= 0:
                self.millSim.AddCommand(Path.Command("M5"), False)
            else:
                spin = "M4" if tc.SpindleDir == "Reverse" else "M3"
                self.millSim.AddCommand(Path.Command(spin, {"S": tc.SpindleSpeed}), False)
            # An operation's path is stored in its work plane's frame, the tool along the
            # frame's Z, and its Placement positions it. The simulator takes path and frame as
            # they are, so a tilted operation cuts with a tilted tool and its arcs stay arcs.
            # The table pose turns the part the way the machine does.
            frame = getattr(op, "Placement", Placement())
            pose, solved = TablePose(machine, frame, positions)
            positions = solved or positions
            angles = [float(solved[ax.name]) for ax in axes] if solved else []
            programFrame = ProgramFrame(self.job, machine, frame, solved)
            self.millSim.SetFrame(frame, pose, indexRate, angles, programFrame)
            # the drill cycles' G98, G99 and G80 as the post writes them
            opCommands = PostUtils.cannedCycleTerminator(op.Path).Commands
            for cmd in opCommands:
                self.millSim.AddCommand(cmd)
            # an operation that turns the rotaries itself leaves them where it ends; solve the
            # next operation's pose from there
            ended = LastRotaryPositions(op, axes)
            if ended:
                positions = dict(positions or {}, **ended)
        self.millSim.BeginSimulation(self.stock, self.quality, self.simDetail)
        if self.baseShape is not None:
            self.millSim.SetBaseShape(self.baseShape, 1)
        # the labels show the spacings the simulator sets up once it has, for these settings
        self.planned = None
        self.planKey = self._planKey()
        self.planPolls = 0
        self.planTimer.start()

    def _planKey(self):
        """Return what the ray spacings depend on: the Job, its checked operations and both
        sliders."""
        return (getattr(self.job, "Name", None), self.recommendedFor, self.quality, self.detail)

    def _pollPlanned(self):
        """Read the spacings the simulator set up, for the labels; stop once read, or after a
        minute (the dexel stock is off, or never drawn), or once the simulator's view is closed."""
        try:
            planned = self.millSim.PlannedRays()
        except FreeCAD.Base.FreeCADError:
            # the simulator's view was closed: asking it makes a new one, which needs a document
            self.planTimer.stop()
            return
        self.planPolls += 1
        if planned is not None:
            self.planned = planned
            self.planTimer.stop()
            self.onAccuracyBarChange()
        elif self.planPolls > PLAN_POLLS:
            self.planTimer.stop()

    def cancel(self):
        """Cancel the simulation"""
        self.simPrefs.Detach(self.prefsObserver)
        self.planTimer.stop()


if FreeCAD.GuiUp:

    class _SliderBand(QtGui.QWidget):
        """A green band under a slider's groove, beneath the values it shows."""

        Color = QtGui.QColor(76, 175, 80)
        Height = 3  # px, at the slider's bottom

        def __init__(self, slider):
            super().__init__(slider)
            self.slider = slider
            self.values = set()
            self.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents)
            slider.installEventFilter(self)
            self.setGeometry(slider.rect())

        def mark(self, values):
            """Mark these slider values; none hides the band."""
            self.values = set(values)
            self.setVisible(bool(self.values))
            self.update()

        def eventFilter(self, watched, event):
            if watched is self.slider and event.type() == QtCore.QEvent.Resize:
                self.setGeometry(self.slider.rect())
            return False

        def paintEvent(self, _event):
            slider = self.slider
            span = max(slider.maximum() - slider.minimum(), 1)
            handle = slider.style().pixelMetric(QtGui.QStyle.PM_SliderLength, None, slider)
            width = slider.width() - handle
            step = width / span
            # right to left, the slider's maximum is at its left
            flipped = slider.invertedAppearance() != slider.isRightToLeft()
            painter = QtGui.QPainter(self)
            painter.setPen(QtCore.Qt.NoPen)
            painter.setBrush(self.Color if slider.isEnabled() else self.Color.lighter(160))
            for value in sorted(self.values):
                x = handle / 2 + QtGui.QStyle.sliderPositionFromValue(
                    slider.minimum(), slider.maximum(), value, width, flipped
                )
                painter.drawRect(
                    QtCore.QRectF(
                        x - step / 2, slider.height() - self.Height, step, self.Height
                    ).intersected(QtCore.QRectF(self.rect()))
                )
            painter.end()


class _PrefObserver:
    """Calls changed when a parameter of the group it is attached to changes: name, or one of
    names."""

    def __init__(self, names, changed):
        self.names = (names,) if isinstance(names, str) else tuple(names)
        self.changed = changed

    def onChange(self, _group, name):
        if name in self.names:
            self.changed()


class CommandCAMSimulate:
    """FreeCAD invoke simulation task panel command"""

    def GetResources(self):
        """Command info"""
        return {
            "Pixmap": "CAM_SimulatorGL",
            "MenuText": QtCore.QT_TRANSLATE_NOOP("CAM_SimulatorGL", "CAM Simulator"),
            "Accel": "P, N",
            "ToolTip": QtCore.QT_TRANSLATE_NOOP("CAM_SimulatorGL", "Simulates G-code on stock"),
        }

    def IsActive(self):
        """Command is active if at least one CAM job exists"""
        if FreeCAD.ActiveDocument is not None:
            for o in FreeCAD.ActiveDocument.Objects:
                if o.Name[:3] == "Job":
                    return True
        return False

    def Activated(self):
        """Activate the simulation"""
        CamSimulation = CAMSimulation()
        CamSimulation.Activate()


if FreeCAD.GuiUp:
    # register the FreeCAD command
    FreeCADGui.addCommand("CAM_SimulatorGL", CommandCAMSimulate())
    FreeCAD.Console.PrintLog("Loading PathSimulator Gui… done\n")
