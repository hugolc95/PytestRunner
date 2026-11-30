VERSION 1.0 CLASS
BEGIN
  MultiUse = -1
END
Attribute VB_Name = "ThisWorkbook"
Attribute VB_GlobalNameSpace = False
Attribute VB_Creatable = False
Attribute VB_PredeclaredId = True
Attribute VB_Exposed = True
Option Explicit

Private Sub Workbook_Open()
    RefreshComparison
End Sub

Private Sub Workbook_SheetChange(ByVal Sh As Object, ByVal Target As Range)
    If Sh.Name <> "Summary" Then Exit Sub
    Dim count As Long
    count = CLng(ThisWorkbook.Worksheets("_PytestRunner").Cells(1, 3).Value2)
    If Not Intersect(Target, Sh.Range("B3")) Is Nothing Then
        RefreshComparison True
    ElseIf Not Intersect(Target, Sh.Range("A7:B" & count + 6)) Is Nothing Then
        RefreshComparison
    End If
End Sub
