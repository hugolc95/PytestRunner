Attribute VB_Name = "Comparison"
Option Explicit

Public Sub RefreshComparison(Optional ByVal applyPreset As Boolean = False)
    Dim previousEvents As Boolean, previousScreen As Boolean
    Dim summary As Worksheet, groups As Worksheet, meta As Worksheet, data As Worksheet
    Dim sourceCount As Long, lastRow As Long, statusRow As Long, i As Long, j As Long, r As Long, d As Long
    Dim selectedCount As Long, changed As Long, selectedTests As Long, sourceIndex As Variant
    Dim selected() As Boolean, pending() As Long, keys As Variant, results() As Variant
    Dim firstCases As String, firstVerdict As String, cases As String, verdict As String
    Dim anyPresent As Boolean, missing As Boolean, differentCases As Boolean, differentVerdict As Boolean
    Dim label As String, rowIndex As Long, preset As String, errorText As String
    Dim comparisonColumn As Variant, resultColumn As Variant, identityColumn As Variant
    Dim positions As Object, displayIds As Variant, displayed() As Variant, displayLastRow As Long
    previousEvents = Application.EnableEvents
    previousScreen = Application.ScreenUpdating
    On Error GoTo Failed
    Application.EnableEvents = False
    Application.ScreenUpdating = False
    Set summary = ThisWorkbook.Worksheets("Summary")
    Set groups = ThisWorkbook.Worksheets("Groups")
    Set meta = ThisWorkbook.Worksheets("_PytestRunner")
    Set data = ThisWorkbook.Worksheets("_SourceData")
    sourceCount = CLng(meta.Cells(1, 3).Value2)
    lastRow = CLng(meta.Cells(1, 4).Value2)
    statusRow = CLng(meta.Cells(1, 6).Value2)
    comparisonColumn = Application.Match("Comparison", groups.Rows(6), 0)
    identityColumn = Application.Match("Element ID", groups.Rows(6), 0)
    If IsError(comparisonColumn) Or IsError(identityColumn) Then Err.Raise 5, , "Keep the original Groups headers."
    ReDim selected(1 To sourceCount)
    ReDim pending(0 To 256)
    If applyPreset Then
        preset = CStr(summary.Range("B3").Value2)
        If preset = "All" Or preset = "None" Then
            For i = 1 To sourceCount
                summary.Cells(i + 6, 1).Value2 = IIf(preset = "All", "Yes", "No")
            Next i
        End If
    Else
        summary.Range("B3").Value2 = "Custom"
    End If
    For i = 1 To sourceCount
        sourceIndex = Application.Match(CStr(summary.Cells(i + 6, 8).Value2), data.Range("A1:A" & sourceCount), 0)
        If IsError(sourceIndex) Then Err.Raise 5, , "A source identifier is missing. Export this comparison again."
        j = CLng(sourceIndex)
        selected(j) = (LCase$(Trim$(CStr(summary.Cells(i + 6, 1).Value2))) = "yes")
        If selected(j) Then selectedCount = selectedCount + 1
        resultColumn = Application.Match("Result: #" & j & " | *", groups.Rows(6), 0)
        If IsError(resultColumn) Then Err.Raise 5, , "A result column is missing. Keep its original header."
        groups.Columns(CLng(resultColumn)).Hidden = Not selected(j)
        label = CStr(summary.Cells(i + 6, 2).Value2) & " | " & CStr(summary.Cells(i + 6, 3).Value2)
        groups.Cells(6, CLng(resultColumn)).Value2 = "Result: #" & j & " | " & label & Chr(10) & CStr(summary.Cells(i + 6, 4).Value2)
        summary.Cells(statusRow + 2 * j - 1, 1).Value2 = "#" & j & " | " & label
        summary.Rows(statusRow + 2 * j - 1).Hidden = Not selected(j)
        summary.Rows(statusRow + 2 * j).Hidden = Not selected(j)
    Next i
    groups.Columns(CLng(comparisonColumn)).Hidden = (selectedCount < 2)
    groups.Rows(6).AutoFit
    If groups.Rows(6).RowHeight < 45 Then groups.Rows(6).RowHeight = 45
    If groups.Rows(6).RowHeight > 120 Then groups.Rows(6).RowHeight = 120
    summary.Rows(statusRow).Hidden = (selectedCount = 0)
    keys = ThisWorkbook.Worksheets("_ComparisonKeys").Range("A7").Resize(lastRow - 6, 3 + 2 * sourceCount).Value2
    ReDim results(1 To lastRow - 6, 1 To 1)
    For r = lastRow - 6 To 1 Step -1
        d = CLng(keys(r, 2))
        If d < 0 Or d > 255 Then Err.Raise 5, , "The tree is too deep."
        If CStr(keys(r, 3)) = "T" Then
            firstCases = "": firstVerdict = ""
            anyPresent = False: missing = False: differentCases = False: differentVerdict = False
            For j = 1 To sourceCount
                If selected(j) Then
                    cases = CStr(keys(r, 2 + 2 * j))
                    verdict = CStr(keys(r, 3 + 2 * j))
                    If cases = "" Then
                        missing = True
                    Else
                        anyPresent = True
                        If firstCases = "" Then
                            firstCases = cases: firstVerdict = verdict
                        Else
                            If cases <> firstCases Then differentCases = True
                            If verdict <> firstVerdict Then differentVerdict = True
                        End If
                    End If
                End If
            Next j
            If anyPresent Then selectedTests = selectedTests + 1
            If selectedCount > 1 And anyPresent Then
                If missing Then
                    results(r, 1) = "Not in all runs"
                ElseIf differentCases Then
                    results(r, 1) = "Cases changed"
                ElseIf differentVerdict Then
                    results(r, 1) = "Different"
                Else
                    results(r, 1) = "Identical"
                End If
                If results(r, 1) <> "Identical" Then
                    changed = changed + 1
                    For j = 0 To d - 1
                        pending(j) = pending(j) + 1
                    Next j
                End If
            End If
        Else
            If selectedCount > 1 Then results(r, 1) = pending(d)
            pending(d) = 0
        End If
    Next r
    Set positions = CreateObject("Scripting.Dictionary")
    For r = 1 To lastRow - 6
        positions.Add CStr(keys(r, 1)), r
    Next r
    displayLastRow = groups.Cells(groups.Rows.Count, CLng(identityColumn)).End(-4162).Row
    If displayLastRow < 7 Then Err.Raise 5, , "The test tree is empty."
    If displayLastRow = 7 Then
        ReDim displayIds(1 To 1, 1 To 1)
        displayIds(1, 1) = groups.Cells(7, CLng(identityColumn)).Value2
    Else
        displayIds = groups.Cells(7, CLng(identityColumn)).Resize(displayLastRow - 6, 1).Value2
    End If
    ReDim displayed(1 To displayLastRow - 6, 1 To 1)
    For r = 1 To displayLastRow - 6
        If positions.Exists(CStr(displayIds(r, 1))) Then
            displayed(r, 1) = results(CLng(positions(CStr(displayIds(r, 1)))), 1)
        End If
    Next r
    groups.Cells(7, CLng(comparisonColumn)).Resize(displayLastRow - 6, 1).Value2 = displayed
    summary.Range("E3").Value2 = selectedCount
    summary.Range("F3").Value2 = IIf(selectedCount > 1, "Different tests", "")
    summary.Range("G3").Value2 = IIf(selectedCount > 1, changed, "")
    summary.Range("C3").Value2 = selectedTests & " tests in selected runs"
    summary.Calculate
CleanUp:
    Application.EnableEvents = previousEvents
    Application.ScreenUpdating = previousScreen
    If errorText <> "" Then MsgBox errorText, vbExclamation, "Excel comparison"
    Exit Sub
Failed:
    errorText = "Could not refresh the comparison: " & Err.Description
    Resume CleanUp
End Sub
